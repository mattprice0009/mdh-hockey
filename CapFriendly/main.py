# TODO
# - Add validation/retries for Excel operations
# - Split helpers.py into nhl_helpers, fantrax_helpers, and azure_helpers
# - Get Offseason/in-season IR from Fantrax settings

# Location of this app: https://entra.microsoft.com/#view/Microsoft_AAD_RegisteredApps

import csv
import json
import os
import re
import requests
import sys
from bs4 import BeautifulSoup
from datetime import date, datetime
from dateutil.relativedelta import relativedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from helpers import (_replace_special_chars, _acquire_azure_token)
from helpers import (
  _K, CACHE_DIR, CAPFRIENDLY_GRAPH_URL_ROOT, FANTRAX_EXPORT_FP, FANTRAX_LEAGUE_URL, FANTRAX_EXPORT_URL, FANTRAX_LEAGUE_ID,
  FANTRAX_LOGIN_COOKIE, INPUTS_DIR, NHL_API_BASE_URL, NHL_API_SEARCH_URL, FANTRAX_TEAM_MAP, FANTRAX_DRAFT_PICKS_URL
)

# Get basic league data from Fantrax that is used globally
payload = {"msgs": [{"method": "getFantasyLeagueInfo", "data": {}}]}
league_data = requests.post(FANTRAX_LEAGUE_URL, json=payload).json()
curr_year = int(league_data["responses"][0]["data"]["fantasySettings"]["season"]["displayYear"].split("-")[0])
season_headers = [ f'{curr_year+i}-{curr_year+(i+1)}' for i in range(0, 8) ]

is_offseason = (curr_year == datetime.today().year) and datetime.today().month < 9

#region Fantrax methods

def match_fantrax_player_to_nhl_player(row):
  """
    Attempt to match the Fantrax player (`row`) to 1 (and only 1) player object
    from the NHL API.
  """
  ft_name = row[_K.PLAYER].strip()
  ft_last_name = ' '.join(ft_name.split()[1:])  # handle last names that are multiple words
  ft_team = row[_K.TEAM].strip()

  search = requests.get(f"{NHL_API_SEARCH_URL}{ft_name}").json()
  if len(search) == 0:
    print(f"ERROR: Search for {ft_name} returned empty list.")
    return "0"

  matches = []
  for player in search:
    nhl_name = _replace_special_chars(player[_K.NAME])
    nhl_last_name = ' '.join(nhl_name.split()[1:])
    nhl_team = player[_K.TEAM_ABBREV]
    if nhl_team == None:
      nhl_team = "(N/A)"

    confidence = 0.0

    # If the full name and the team matches, we're highly confident
    if nhl_name == ft_name and nhl_team == ft_team:
      confidence = 1.0

    # If the full name is right, we're pretty confident even if the team is wrong
    # NHL.com seems to take some time to update the backend after trades
    elif nhl_name == ft_name:
      confidence = 0.7

    # If last name and the team match, we're partially confident
    elif nhl_last_name == ft_last_name and nhl_team == ft_team:
      confidence = 0.5

    # If just the last name matches, we're least confident
    elif nhl_last_name == ft_last_name:
      confidence = 0.3

    matches.append((player, confidence))

  # If we only have one match, return it
  if len(matches) == 1:
    return matches[0][0]

  # Or if we have one match greater than the others
  matches = sorted(matches, key=lambda x: x[1], reverse=True)
  if len(matches) > 1 and matches[0][1] > matches[1][1]:
    return matches[0][0]

  # If we get here, we need help disambiguating
  print(f"ERROR: Trouble finding matches for {ft_name}.")

  return None

def download_fantrax_csv():
  headers = { 'Cookie': FANTRAX_LOGIN_COOKIE}
  player_data = requests.get(FANTRAX_EXPORT_URL, headers=headers)

  # TODO: This is hideous, but I don't feel like fixing it.
  # The goal is IFF the player_data is in json format, print the error text
  # But if it's not in JSON format it's good and we want to use the .text below
  try:
    print("ERROR: " + player_data.json()["pageError"]["text"])
    quit()
  except:
    pass 

  if not os.path.exists(INPUTS_DIR):
    os.mkdir(INPUTS_DIR)  # init directory
  with open(FANTRAX_EXPORT_FP, 'w') as csvfile:
    csvfile.write(player_data.text)

def load_fantrax_data_from_file():
  player_objs = []
  with open(FANTRAX_EXPORT_FP, 'r') as csvfile:
    csvreader = csv.DictReader(csvfile, delimiter=',')
    for row in csvreader:
      row[_K.AAV] = int(re.sub(r'\D', '', row[_K.AAV]))  # remove commas rom AAV
      player_objs.append(row)
  return player_objs

def calculate_expiry_status(output_obj, num_years):
  dob = date.fromisoformat(output_obj[_K.DOB])

  exp_year = season_headers[num_years].split("-")[0]
  exp_date = date.fromisoformat(
    f"{exp_year}-09-15"
  )  # Season rollover date. Also Defined in the Summary!Q10

  difference_in_years = relativedelta(exp_date, dob).years

  if "ELC" in output_obj[_K.CONTRACT]:
    return f"RFA ({difference_in_years}*)"
  elif output_obj[_K.PLAYER] and (
    (difference_in_years < 26 and output_obj[_K.POSITION] != "G") or
    (difference_in_years < 28 and output_obj[_K.POSITION] == "G")):
    return f"RFA ({difference_in_years})"
  else:
    return f"UFA ({difference_in_years})"

def merge_data(fantrax_data, fantrax_to_nhl):
  """
    For each player in `fantrax_data`, generate an output object containing
    supplemental data from the NHL players' data.
  """
  merged_data = []
  for row in fantrax_data:
    ft_id = row["ID"]
    if ft_id not in fantrax_to_nhl:
      continue

    output_obj = {
      **row,
      **{
        # Rename these below few keys
        _K.DOB: fantrax_to_nhl[ft_id]["DOB"],
        _K.POSITION: row['Position'].replace(',', '/'),
        _K.TEAM: row['Status'],
      }
    }

    # Set IR status, but not over the summer
    if output_obj['Roster Status'] == 'Inj Res' and not is_offseason:
      output_obj[_K.IR] = 'Y'
    else:
      output_obj[_K.IR] = ''

    # Copy salary values into each separate year.
    #   Ex: If current season is 23-24 and contract is "07/2026", copy AAV value
    #   into "2023-2024", "2024-2025", and "2025-2026" keys. Set other future,
    #   non-contract years to empty strings.
    num_years_to_set = 0
    if 'ELC' in output_obj[_K.CONTRACT]:
      num_years_to_set = 3  # ELC is 3 years
    elif output_obj[_K.CONTRACT] == 'Stream':
      num_years_to_set = 1  # Stream is 1 year
    elif output_obj[_K.CONTRACT] == 'Expire':
      num_years_to_set = 0 # Stream from last year, 0 years
    else:
      output_obj[_K.CONTRACT
                 ] = f"'0{output_obj[_K.CONTRACT]}"  # Escape for Excel formatting
      # Calculate number of years based off standard contract label (e.g. "07/2027")
      expire_year = output_obj[_K.CONTRACT].split('/')[1]
      for i, header in enumerate(season_headers):
        if header.split('-')[1] == expire_year:
          num_years_to_set = i + 1
    for i, header in enumerate(season_headers):
      if i < num_years_to_set:
        output_obj[header] = output_obj[_K.AAV]
      elif i == num_years_to_set:
        output_obj[header] = calculate_expiry_status(output_obj, num_years_to_set)
      else:
        output_obj[header] = ''
    merged_data.append(output_obj)
  return merged_data

def get_fantrax_to_nhl_ids_map(fantrax_data):
  # Load from cached IDs file
  try:
    with open(f"{CACHE_DIR}/player_ids.json", "r") as f:
      try:
        fantrax_id_to_nhl_id = json.load(f)
      except:
        print("ERROR: Could not read cached json ids file")
        return {}
  except:
    print("ERROR: Cache datafile not found")
    return {}

  # Apply manual overrides for players unavailable through the NHL API.
  try:
    with open(os.path.join(os.path.dirname(__file__), "playeroverrides.json"), "r") as f:
      fantrax_id_to_nhl_id.update(json.load(f))
  except (OSError, json.JSONDecodeError):
    print("ERROR: Could not read player overrides")
    return {}

  for row in fantrax_data:
    fantrax_id = row[_K.ID]
    if fantrax_id not in fantrax_id_to_nhl_id:
      matched_player = match_fantrax_player_to_nhl_player(row)
      if matched_player:
        dob = requests.get(f"{NHL_API_BASE_URL}player/{matched_player[_K.PLAYER_ID]}/landing").json()["birthDate"]
        print(f"FOUND: {row[_K.PLAYER]} {matched_player[_K.NAME]} {dob}")
        fantrax_id_to_nhl_id[fantrax_id] = { "nhl_id" : matched_player[_K.PLAYER_ID], "name" : row[_K.PLAYER], "DOB" : dob }

  # Write the updated cache file
  try:
    with open(f"{CACHE_DIR}/player_ids.json", "w") as f:
      json.dump(fantrax_id_to_nhl_id, f)
  except:
    print("ERROR: Cache datafile not found")

  return fantrax_id_to_nhl_id

def get_contract_data():
  # 1. get fantrax CSV
  try:
    download_fantrax_csv()
    fantrax_data = load_fantrax_data_from_file()
  except:
    print("ERROR: Failed to download data from Fantrax. Aborting.")
    quit()

  # 2. Step through each Fantrax player and match them to their NHL.com ID, which is cached
  fantrax_id_to_nhl_id = get_fantrax_to_nhl_ids_map(fantrax_data)
  if fantrax_id_to_nhl_id == {}:
    print("ERROR: Failed to get NHL IDs. Aborting.")
    quit()

  # 3. merge together
  merged_data = merge_data(fantrax_data, fantrax_id_to_nhl_id)
  if len(merged_data) == 0:
    print('ERROR: Failed to get any data from Fantrax. Aborting.')
    quit()

  headers = [_K.PLAYER, _K.IR, _K.TEAM, _K.DOB, _K.AGE, _K.POSITION, _K.CONTRACT] + season_headers
  contract_data = list(list(player[k] for k in headers) for player in merged_data)

  return contract_data

def get_caphit_data():
  headers = {
    'Cookie': FANTRAX_LOGIN_COOKIE,
    'Accept': 'application/json',
    'Content-Type': 'application/json',
  }
  api_url = 'https://www.fantrax.com/fxpa/req'
  request_context = {
    'uiv': 3,
    'refUrl': f'https://www.fantrax.com/fantasy/league/{FANTRAX_LEAGUE_ID}/team/roster',
    'dt': 0,
    'at': 0,
    'tz': 'Etc/UTC',
  }

  def request_fantrax(method, data):
    payload = {
      **request_context,
      'msgs': [{'method': method, 'data': data}],
    }
    response = requests.post(
      api_url,
      params={'leagueId': FANTRAX_LEAGUE_ID},
      headers=headers,
      json=payload,
      timeout=30,
    )
    response.raise_for_status()
    responses = response.json().get('responses')
    if not isinstance(responses, list) or len(responses) != 1:
      raise RuntimeError(f'Fantrax returned an unexpected response for {method}')
    result = responses[0]
    if result.get('errors'):
      raise RuntimeError(f'Fantrax API error for {method}: {result["errors"]}')
    return result.get('data') or {}

  teams = request_fantrax('getFantasyTeams', {}).get('fantasyTeams')
  if not isinstance(teams, list):
    raise RuntimeError('Fantrax did not return the league teams')

  hit_data = []
  for team in teams:
    team_id = FANTRAX_TEAM_MAP.get(team.get('id'))
    if team_id is None:
      raise RuntimeError(f'Fantrax returned an unmapped team: {team.get("id")}')

    roster_data = request_fantrax(
      'getTeamRosterInfo',
      {'leagueId': FANTRAX_LEAGUE_ID, 'teamId': team['id']},
    )
    penalty_data = roster_data.get('capHitPenaltyData')
    if penalty_data is None:
      # Fantrax omits the section entirely for teams with no cap penalties.
      penalty_rows = []
    else:
      penalty_rows = penalty_data.get('tableData')
    if not isinstance(penalty_rows, list):
      raise RuntimeError(
        f'Fantrax did not return cap hit penalties for {team.get("shortName", team["id"])}'
      )

    for penalty in penalty_rows:
      note = (penalty.get('description') or '').strip()
      note_lower = note.lower()
      end_year = int(penalty['endingSeasonYear'])
      num_years = end_year - curr_year + 1

      # Skip penalties that are just streamer drops.
      if num_years <= 0 and 'penalty is 0%' in note_lower:
        continue

      hit_digits = re.sub(r'\D', '', penalty.get('salaryAmount', ''))
      if not hit_digits:
        raise ValueError(f'Invalid Fantrax penalty amount: {penalty.get("salaryAmount")!r}')
      hit_val = int(hit_digits)

      if num_years <= 0 and hit_val == 0:
        print('ERROR: Hits need updating')

      scorer = penalty.get('scorer') or {}
      player = scorer.get('name') or note
      hit_type = 'Retention' if any(
        word in note_lower for word in ('retain', 'retention', 'trade')
      ) else 'Buyout'

      row = [player, '', team_id, '', '', '', hit_type]
      for year in range(8):
        row.append(hit_val if year < num_years else '')
      hit_data.append(row)

  return hit_data

#endregion
#region azure/excel functions

def unprotect_sheet(sheet, token):
  request_with_retries(f"{sheet}/protection/unprotect", {'Authorization': f'Bearer {token}'}, method="POST")

def protect_sheet(sheet, token):
  request_with_retries(f"{sheet}/protection/protect", {'Authorization': f'Bearer {token}'}, method="POST")

def request_with_retries(url, headers, method="GET", json=None, num_retries=5):
  # I have no clue why, but hitting this endpoint before the one I want to hit fixes my auth issues. I think it's a security bug, but /shrug
  resp = requests.get(f"https://graph.microsoft.com/v1.0/me/drive/items/56555516577EABF8!64168/content", headers=headers)

  retries = 0
  while retries < num_retries:
    if method == "GET":
      resp = requests.get(url, headers=headers)
    elif method == "POST":
      resp = requests.post(url, headers=headers, json=json)
    elif method == "PATCH":
      resp = requests.patch(url, headers=headers, json=json)
    else:
      print(f"ERROR: Unsupported method {method} in request_with_retries")
      quit()

    retries += 1

    if resp.status_code < 300:
      break

  print(f"ERROR: {resp.status_code} from {url}" if resp.status_code >= 300 else resp.status_code)
  return resp

def get_existing_range(table, token):
  print("Getting existing range...")
  resp = request_with_retries(f"{table}/range", {'Authorization': f'Bearer {token}'})

  addr_range = resp.json()['address']
  addr_range = addr_range.replace("A1", "A2")
  addr_range = addr_range.split("!")[1]

  return addr_range

def add_data_to_table(table, data, token):
  print(f'Adding to {table.split("/")[-1]} table from CSV...')
  request_with_retries(f"{table}/rows", {'Authorization': f'Bearer {token}'}, method="POST", json={'values': data, 'index': None})

def delete_old_range(sheet, range, token):
  print(f'Deleting existing {sheet} table...')
  request_with_retries(f"{CAPFRIENDLY_GRAPH_URL_ROOT}/worksheets/{sheet}/range(address='{range}')/delete", {'Authorization': f'Bearer {token}'}, method="POST", json={'shift': 'Up'})

#endregion

def update_bid_grid(token):
  headers = { 'Cookie': FANTRAX_LOGIN_COOKIE}
  BID_GRID_SHEET = f'{CAPFRIENDLY_GRAPH_URL_ROOT}/worksheets/Bid Grid'

  year_response = request_with_retries(f"{BID_GRID_SHEET}/range(address='J2')", {'Authorization': f'Bearer {token}'})
  base_year = int(year_response.json()['values'][0][0])

  # Set up the mapping
  pick_map = {}
  for team_id in FANTRAX_TEAM_MAP:
    pick_map[team_id] = {base_year: [0]*5, base_year+1: [0]*5, base_year+2: [0]*5}

  for year in range(base_year, base_year+3):
    response_text = requests.get(FANTRAX_DRAFT_PICKS_URL + f"&season={year}&viewType=TEAM", headers=headers).text
    soup = BeautifulSoup(response_text, 'html.parser')
    pick_data = soup.find_all('div', {'class': 'draftResultsBlock'})

    # Get the picks for each team in that year
    for div in pick_data:
      if "Skipped Picks" in div.text:
        continue

      team_id = div.find('a')['href'].split("=")[-1]

      for pick in div.find_all('tr')[1:]: # skip header
        round = int(pick.find('td').text)
        if round > 4:
          break

        pick_map[team_id][year][round] += 1

  # Convert the map to a flat row/col array
  rows = []
  for team in pick_map:
    row = [FANTRAX_TEAM_MAP[team]]

    can_upgrade = False

    # Four firsts and four seconds, at least one of each in current year and three of each in first two years
    if pick_map[team][base_year][1] > 0 \
    and (pick_map[team][base_year][2] > 0 or pick_map[team][base_year][1] > 1) \
    and (pick_map[team][base_year][1] + pick_map[team][base_year+1][1]) >= 3 \
    and (pick_map[team][base_year][2] + pick_map[team][base_year+1][2] + pick_map[team][base_year][1] + pick_map[team][base_year+1][1] - 3) >= 3 \
    and (pick_map[team][base_year][1] + pick_map[team][base_year+1][1] + pick_map[team][base_year+2][1]) >= 4 \
    and (pick_map[team][base_year][2] + pick_map[team][base_year+1][2] + pick_map[team][base_year+2][2] + pick_map[team][base_year][1] + pick_map[team][base_year+1][1] + pick_map[team][base_year+2][1] - 4) >= 4:
      row.append("Yes")
      can_upgrade = True
    else:
      row.append("No")

    # Four firsts, at least one in current year and three in first two years
    if pick_map[team][base_year][1] > 0 \
    and (pick_map[team][base_year][1] + pick_map[team][base_year+1][1]) >= 3 \
    and (pick_map[team][base_year][1] + pick_map[team][base_year+1][1] + pick_map[team][base_year+2][1]) >= 4:
      row.append("Yes")
      can_upgrade = True
    else:
      row.append("Upgrade" if can_upgrade else "No")

    # Two firsts, at least one in current year
    if pick_map[team][base_year][1] > 0 and (pick_map[team][base_year][1] + pick_map[team][base_year+1][1]) >= 2:
      row.append("Yes")
      can_upgrade = True
    else:
      row.append("Upgrade" if can_upgrade else "No")

    # 1st round pick
    if pick_map[team][base_year][1] > 0:
      row.append("Yes")
      can_upgrade = True
    else:
      row.append("Upgrade" if can_upgrade else "No")

    # 2nd round pick
    if pick_map[team][base_year][2] > 0:
      row.append("Yes")
      can_upgrade = True
    else:
      row.append("Upgrade" if can_upgrade else "No")

    # 3rd round pick
    if pick_map[team][base_year][3] > 0:
      row.append("Yes")
      can_upgrade = True
    else:
      row.append("Upgrade" if can_upgrade else "No")

    # 4th round pick
    if pick_map[team][base_year][4] > 0:
      row.append("Yes")
    else:
      row.append("Upgrade" if can_upgrade else "No")

    rows.append(row)

  print("Updating Bid Grid...")
  unprotect_sheet(BID_GRID_SHEET, token)
  request_with_retries(f"{BID_GRID_SHEET}/range(address='A4:H21')", {'Authorization': f'Bearer {token}'}, method="PATCH", json={'values': rows})
  protect_sheet(BID_GRID_SHEET, token)

def generate_data_for_capfriendly():
  contract_data = get_contract_data()
  caphit_data = get_caphit_data()

  result = _acquire_azure_token()
  if "access_token" not in result:
    print("ERROR: Unable to get Azure access_token. Aboritng.")
    quit()

  token = result["access_token"]

  CONTRACTS_SHEET = f'{CAPFRIENDLY_GRAPH_URL_ROOT}/worksheets/All Contracts'
  CONTRACTS_TABLE = f'{CONTRACTS_SHEET}/tables/Players'
  HITS_SHEET = f'{CAPFRIENDLY_GRAPH_URL_ROOT}/worksheets/All Penalties'
  HITS_TABLE = f'{HITS_SHEET}/tables/Hits'
  SUMMARY_SHEET = f'{CAPFRIENDLY_GRAPH_URL_ROOT}/worksheets/Summary'

  unprotect_sheet(CONTRACTS_SHEET, token)
  contracts_range = get_existing_range(CONTRACTS_TABLE, token) # Get the range of the existing contracts to delete later
  add_data_to_table(CONTRACTS_TABLE, contract_data, token) # Add the players from our new object
  delete_old_range("All Contracts", contracts_range, token) # Finally delete all the previous rows
  protect_sheet(CONTRACTS_SHEET, token)

  unprotect_sheet(HITS_SHEET, token)
  hits_range = get_existing_range(HITS_TABLE, token) # Get the range of the existing contracts to delete later
  add_data_to_table(HITS_TABLE, caphit_data, token) # Add the players from our new object
  delete_old_range("All Penalties", hits_range, token) # Finally delete all the previous rows
  protect_sheet(HITS_SHEET, token)

  # Update the bid grid for offseason planning
  update_bid_grid(token)

  # Update the last updated timestamp
  print("Updating last updated timestamp...")
  unprotect_sheet(SUMMARY_SHEET, token)
  timestamp = datetime.now(ZoneInfo("America/New_York")).strftime("%Y/%m/%d %H:%M") + " EST"
  request_with_retries(f"{SUMMARY_SHEET}/range(address='A25')", {'Authorization': f'Bearer {token}'}, method="PATCH", json={'values': [[timestamp]]})
  print("Sorting Summary by cap space...")
  request_with_retries(f"{SUMMARY_SHEET}/range(address='A2:L20')/sort/apply", {'Authorization': f'Bearer {token}'}, method="POST", json={'fields': [{'key': 11, 'ascending': False}], 'hasHeaders': True})
  protect_sheet(SUMMARY_SHEET, token)

  # check for violations
  if is_offseason:
    print("Skipping violation checks for offseason")
  else:
    print("Checking for violations...")
    resp = request_with_retries(f"{SUMMARY_SHEET}/usedRange", {'Authorization': f'Bearer {token}'})

    data = resp.json()["values"]
    for n in range(2, 20):
      if data[n][4] < data[3][15]:
        print(f"ERROR: Roster Minimum Violation Found for team {data[n][1]}")
      if data[n][5] < data[1][15]:
        print(f"ERROR: Cap Floor Violation Found for team {data[n][1]}")
      if data[n][7] > 6 or data[n][8] > data[8][15]:
        print(f"ERROR: Retention Violation Found for team {data[n][1]}")
      if data[n][11] > data[2][15]:
        print(f"ERROR: Cap Ceiling Violation Found for team {data[n][1]}")

if __name__ == '__main__':
  generate_data_for_capfriendly()
