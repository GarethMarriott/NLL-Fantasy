"""
Django management command to fetch NLL player stats from nllstats.com JSON data

Usage:
    python manage.py fetch_nll_stats --season 2026 --week 1
    python manage.py fetch_nll_stats --season 2026  # fetches all weeks
    python manage.py fetch_nll_stats --dry-run  # preview without saving
"""

import requests
import json
import io
import zipfile
from datetime import datetime, timedelta
import pytz
from django.core.management.base import BaseCommand
from web.models import Player, PlayerNLLTeam, Week, Game, PlayerGameStat


class Command(BaseCommand):
    help = 'Fetch NLL player statistics from nllstats.com JSON data'

    def add_arguments(self, parser):
        parser.add_argument(
            '--season',
            type=int,
            default=2026,
            help='Season year (default: 2026)'
        )
        parser.add_argument(
            '--week',
            type=int,
            help='Specific week number to fetch (default: all weeks)'
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Show what would be imported without saving to database'
        )
        parser.add_argument(
            '--historical',
            action='store_true',
            help='Import completed NLLStats seasons from 2020 through 2025'
        )

    def handle(self, *args, **options):
        season = options['season']
        week_filter = options['week']
        dry_run = options['dry_run']
        historical = options['historical']

        if historical and week_filter:
            self.stdout.write(self.style.ERROR('--week cannot be used with --historical'))
            return

        if dry_run:
            self.stdout.write(self.style.WARNING('DRY RUN MODE - No changes will be saved'))

        # Download the JSON data ZIP file (same source the website uses)
        zip_url = 'https://nllstats.com/json/jsonfiles.zip'
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        }

        try:
            self.stdout.write(f'Downloading data from {zip_url}...')
            response = requests.get(zip_url, headers=headers, timeout=60)
            response.raise_for_status()

            # Extract ZIP file in memory
            self.stdout.write('Extracting JSON files from ZIP...')
            zip_file = zipfile.ZipFile(io.BytesIO(response.content))

            # Read the necessary JSON files
            data = {}
            required_files = ['games.json', 'player_seasons.json', 'players.json', 'teams.json', 'game_scoring.json', 'jerseynumbers.json', 'schedule.json']
            
            for filename in zip_file.namelist():
                if filename in required_files:
                    with zip_file.open(filename) as f:
                        content = json.load(f)
                        # JSON structure: {"now": "timestamp", "games": [...]}
                        data_key = filename.replace('.json', '')
                        data[data_key] = content.get(data_key, [])
                        self.stdout.write(f'  * Loaded {len(data[data_key])} {data_key} records')
            
            # Check if we got the data we need
            if 'games' not in data or 'player_seasons' not in data:
                self.stdout.write(self.style.ERROR('Required data files not found in ZIP'))
                return

            available_seasons = sorted({
                game.get('season')
                for game in data['games']
                if isinstance(game.get('season'), int)
            })
            seasons_to_import = (
                [year for year in available_seasons if 2020 <= year <= 2025]
                if historical else [season]
            )
            if not seasons_to_import:
                self.stdout.write(self.style.ERROR('No matching seasons found in the NLLStats archive'))
                return

            for season_to_import in seasons_to_import:
                self.stdout.write(self.style.MIGRATE_HEADING(
                    f'\nImporting {season_to_import} ({"historical" if historical else "requested"})...'
                ))
                stats_result = self.process_stats(
                    data, season_to_import, week_filter, dry_run, preserve_current_player_profile=historical
                )
                schedule_result = self.process_schedule(data, season_to_import, week_filter, dry_run)
                scores_result = self.process_game_scores(data, season_to_import, week_filter, dry_run)

                self.stdout.write(self.style.SUCCESS(
                    f'Stats - Created: {stats_result["created"]}, Updated: {stats_result["updated"]}, Skipped: {stats_result["skipped"]}'
                ))
                self.stdout.write(self.style.SUCCESS(
                    f'Schedule - Created: {schedule_result["created"]}, Updated: {schedule_result["updated"]}'
                ))
                self.stdout.write(self.style.SUCCESS(
                    f'Scores - Updated: {scores_result["updated"]}'
                ))

        except requests.RequestException as e:
            self.stdout.write(self.style.ERROR(f'Error fetching data: {e}'))
        except zipfile.BadZipFile as e:
            self.stdout.write(self.style.ERROR(f'Error extracting ZIP file: {e}'))
        except Exception as e:
            self.stdout.write(self.style.ERROR(f'Unexpected error: {e}'))
            import traceback
            traceback.print_exc()

    def process_stats(self, data, season_filter, week_filter, dry_run, preserve_current_player_profile=False):
        """Process game and player data to create weekly stats"""
        stats_created = 0
        stats_updated = 0
        stats_skipped = 0

        # Rookie status applies only to the player's recorded rookie season.
        expired_rookies = Player.objects.filter(
            is_rookie=True,
            rookie_season__lt=season_filter,
        )
        expired_rookie_count = expired_rookies.count()
        if expired_rookie_count and not dry_run:
            expired_rookies.update(is_rookie=False)
        if expired_rookie_count:
            action = 'Would clear' if dry_run else 'Cleared'
            self.stdout.write(f'{action} rookie status for {expired_rookie_count} prior-season player(s)')

        # Filter games by season
        games = [g for g in data['games'] if g.get('season') == season_filter]
        self.stdout.write(f'\nProcessing {len(games)} games from {season_filter} season...')

        # Build player lookup dictionary by root_player_id
        players_by_id = {p['id']: p for p in data.get('players', [])}
        
        # Build team lookup dictionary by ID
        teams_by_id = {t['id']: t for t in data.get('teams', [])}
        
        # Helper function to convert numeric team IDs to team names
        def convert_team_id_to_name(team_value):
            """Convert numeric team ID to team name if needed"""
            if not team_value:
                return team_value
            # If it's a numeric ID, try to convert it
            if isinstance(team_value, int) or (isinstance(team_value, str) and team_value.isdigit()):
                team_id = int(team_value) if isinstance(team_value, str) else team_value
                team_obj = teams_by_id.get(team_id)
                if team_obj:
                    return team_obj.get('team', team_value)
            # If it's already a team name, return as-is
            return team_value
        
        # Build jersey number lookup dictionary by player_id
        jersey_numbers = {}
        for jersey in data.get('jerseynumbers', []):
            player_id = jersey.get('player_id')
            number = jersey.get('jersey_num')
            if player_id and number is not None:
                jersey_numbers[player_id] = number
        
        # Build rookie status lookup from player_seasons data
        # player_seasons is indexed by (player_id, season) and has a 'rookie' field
        rookie_by_player_season = {}
        player_seasons = {}
        rookie_season_by_player = {}
        for season_data in data.get('player_seasons', []):
            player_id = season_data.get('player_id')
            season = season_data.get('season')
            is_rookie = season_data.get('rookie', False)
            if player_id and season:
                rookie_by_player_season[(player_id, season)] = is_rookie
                player_seasons.setdefault(player_id, set()).add(season)
                if is_rookie:
                    rookie_season_by_player[player_id] = min(
                        rookie_season_by_player.get(player_id, season),
                        season,
                    )
        
        self.stdout.write(f'Loaded rookie status for {len(rookie_by_player_season)} player-season combinations')

        # Process game_scoring data (this has individual player stats per game)
        game_scoring = data.get('game_scoring', [])
        
        if not game_scoring:
            self.stdout.write(self.style.WARNING('No game_scoring data found - stats may be incomplete'))
        else:
            self.stdout.write(f'Found {len(game_scoring)} total player stat records')
        
        # Group game_scoring by game_id and filter by season
        stats_by_game = {}
        for stat in game_scoring:
            # Only include stats for the target season
            if stat.get('season') != season_filter:
                continue
            
            game_id = stat.get('game_id')
            if game_id not in stats_by_game:
                stats_by_game[game_id] = []
            stats_by_game[game_id].append(stat)
        
        self.stdout.write(f'Found stats for {len(stats_by_game)} games in {season_filter} season')

        # Separate regular season and playoff games
        regular_games = [g for g in games if not g.get('playoffs')]
        playoff_games = [g for g in games if g.get('playoffs')]
        
        # Find the max regular season week to offset playoff weeks
        max_regular_week = max([g.get('week', 0) for g in regular_games]) if regular_games else 0
        
        self.stdout.write(f'Regular season weeks: 1-{max_regular_week}')
        if playoff_games:
            self.stdout.write(f'Playoff games found: {len(playoff_games)} games')

        # Group games by week to calculate week date ranges
        games_by_week = {}
        for game in games:
            week_number = game.get('week', 1)
            is_playoff = game.get('playoffs', False)
            
            # Offset playoff week numbers to come after regular season
            if is_playoff:
                week_number = max_regular_week + week_number
            
            if week_number not in games_by_week:
                games_by_week[week_number] = []
            games_by_week[week_number].append(game)

        # Create Week objects with proper date ranges
        weeks_created = {}
        if not dry_run:
            for week_number, week_games in games_by_week.items():
                # Parse game dates to find start and end of week
                game_dates = []
                # Check if any game in this week is a playoff game
                is_playoff_week = False
                for game in week_games:
                    date_str = game.get('dt')
                    if date_str:
                        try:
                            game_date = datetime.strptime(date_str, '%b %d, %Y %H:%M:%S').date()
                            game_dates.append(game_date)
                        except ValueError:
                            pass
                    
                    # Check for playoff indicators in the game data
                    # The 'playoffs' field is the definitive indicator
                    if game.get('playoffs') == True:
                        is_playoff_week = True
                
                if game_dates:
                    start_date = min(game_dates)
                    end_date = max(game_dates)
                else:
                    # Fallback if no dates found
                    start_date = datetime(season_filter, 1, 1).date()
                    end_date = start_date + timedelta(days=7)
                
                week, created = Week.objects.get_or_create(
                    season=season_filter,
                    week_number=week_number,
                    defaults={
                        'start_date': start_date,
                        'end_date': end_date,
                        'is_playoff': is_playoff_week
                    }
                )
                
                # Update is_playoff field for existing weeks if it changed
                if not created and week.is_playoff != is_playoff_week:
                    week.is_playoff = is_playoff_week
                    week.save()
                
                weeks_created[week_number] = week
                playoff_indicator = " (PLAYOFF)" if is_playoff_week else ""
                if created:
                    self.stdout.write(f'Created Week {week_number}: {start_date} to {end_date}{playoff_indicator}')
                elif week.is_playoff != is_playoff_week:
                    self.stdout.write(f'Updated Week {week_number} playoff status{playoff_indicator}')

        # Process each game and create per-game stats
        for game in games:
            game_id = game.get('id')
            week_number = game.get('week', 1)
            is_playoff = game.get('playoffs', False)
            
            # Offset playoff week numbers to match what we stored
            if is_playoff:
                week_number = max_regular_week + week_number
            game_date_str = game.get('dt')
            
            # Skip if filtering by week and this isn't it
            if week_filter and week_number != week_filter:
                continue

            # Get Week object and create Game object
            if not dry_run:
                week = weeks_created.get(week_number)
                if not week:
                    continue
                
                # Parse game date
                try:
                    game_date = datetime.strptime(game_date_str, '%b %d, %Y %H:%M:%S').date()
                except (ValueError, TypeError):
                    game_date = week.start_date
                
                # Create or get Game for this specific game
                home_team = game.get('home', 'TBA')
                away_team = game.get('away', 'TBA')
                
                # Convert numeric IDs to team names
                home_team = convert_team_id_to_name(home_team)
                away_team = convert_team_id_to_name(away_team)
                
                try:
                    game_obj, created = Game.objects.get_or_create(
                        nll_game_id=str(game_id),
                        defaults={
                            'week': week,
                            'date': game_date,
                            'home_team': home_team,
                            'away_team': away_team,
                        }
                    )
                    if not created and game_obj.week_id != week.id:
                        game_obj.week = week
                        game_obj.save(update_fields=['week'])
                except Exception as e:
                    # If game already exists with same date/teams, try to get it by those fields
                    try:
                        game_obj = Game.objects.get(
                            date=game_date,
                            home_team=home_team,
                            away_team=away_team
                        )
                    except:
                        # If we can't find or create, skip this game's stats
                        game_obj = None
            else:
                week = None
                game_obj = None

            # Get stats for this game
            game_stats_list = stats_by_game.get(game_id, [])
            
            if not game_stats_list:
                continue

            # Determine winning team (for goalie wins)
            winner_team_id = game.get('winner')
            
            # Process each player's stats for this specific game
            for stat in game_stats_list:
                # Use root_player_id to look up player info
                root_player_id = stat.get('root_player_id')
                player_data = players_by_id.get(root_player_id)
                
                if not player_data:
                    stats_skipped += 1
                    continue

                # Find or create player in our database
                jersey_number = jersey_numbers.get(root_player_id)
                
                # Get team name for this player
                team_id = stat.get('team_id')
                team_name = None
                if team_id and team_id in teams_by_id:
                    team_name = teams_by_id[team_id].get('team')
                
                # Get rookie status for this player in this season
                is_rookie = rookie_by_player_season.get((root_player_id, season_filter), False)
                
                seasons_played = len({season for season in player_seasons.get(root_player_id, set()) if season <= season_filter})
                player = self.find_or_create_player(
                    player_data,
                    stat,
                    jersey_number,
                    team_name,
                    is_rookie,
                    rookie_season_by_player.get(root_player_id),
                    seasons_played,
                    season_filter,
                    dry_run,
                    preserve_current_player_profile,
                )
                
                if not player:
                    stats_skipped += 1
                    continue

                if not dry_run and team_name:
                    PlayerNLLTeam.objects.update_or_create(
                        player=player,
                        season=season_filter,
                        defaults={'nll_team': team_name},
                    )

                if not dry_run and not game_obj:
                    stats_skipped += 1
                    continue
                
                # Create PlayerGameStat for this specific game
                if not dry_run:
                    stat_data = {
                        'goals': stat.get('goals', 0) or 0,
                        'assists': stat.get('assists', 0) or 0,
                        'loose_balls': stat.get('lb', 0) or 0,
                        'turnovers': stat.get('turnovers', 0) or 0,
                        'caused_turnovers': stat.get('cto', 0) or 0,
                        'blocked_shots': stat.get('blocked', 0) or 0,
                        'wins': stat.get('win', 0) or 0,
                        'saves': stat.get('sv', 0) or 0,
                        'goals_against': stat.get('ga', 0) or 0,
                    }
                    
                    game_stat_obj, created = PlayerGameStat.objects.update_or_create(
                        player=player,
                        game=game_obj,
                        defaults=stat_data
                    )
                    
                    if created:
                        stats_created += 1
                    else:
                        stats_updated += 1
                else:
                    stats_created += 1

        return {
            'created': stats_created,
            'updated': stats_updated,
            'skipped': stats_skipped
        }

    def find_or_create_player(self, player_data, stat, jersey_number, team_name, is_rookie, rookie_season, seasons_played, season, dry_run, preserve_current_player_profile=False):
        """Find a player in our database by NLL stats ID, or create if not found"""
        # Get NLL stats player ID
        nll_player_id = player_data.get('id')
        if not nll_player_id:
            return None
        
        # Convert to string for external_id field
        external_id = str(nll_player_id)
        
        # Parse name from "First Last" or "First Middle Last" format
        full_name = player_data.get('name', '').strip()
        
        if not full_name:
            return None

        # Split name into parts
        name_parts = full_name.split()
        if len(name_parts) < 2:
            return None
        
        first_name = name_parts[0]
        last_name = ' '.join(name_parts[1:])  # Handle middle names and multi-word last names
        middle_name = name_parts[1] if len(name_parts) == 3 else ''
        
        # Try to find by external_id first (most reliable)
        try:
            player = Player.objects.get(external_id=external_id)

            if preserve_current_player_profile:
                return player
            
            # Update name, jersey number, or team if changed
            needs_update = False
            if player.first_name != first_name or player.last_name != last_name:
                player.first_name = first_name
                player.last_name = last_name
                if middle_name and not player.middle_name:
                    player.middle_name = middle_name
                needs_update = True
            
            if jersey_number is not None and player.number != jersey_number:
                player.number = jersey_number
                needs_update = True
            
            if team_name and player.nll_team != team_name:
                player.nll_team = team_name
                needs_update = True
            
            # Update biography fields from player_data
            if player_data.get('shoots') and player.shoots != player_data.get('shoots'):
                player.shoots = player_data.get('shoots')
                needs_update = True
            if player_data.get('height') and player.height != player_data.get('height'):
                player.height = player_data.get('height')
                needs_update = True
            if player_data.get('weight') and player.weight != player_data.get('weight'):
                player.weight = player_data.get('weight')
                needs_update = True
            if player_data.get('hometown') and player.hometown != player_data.get('hometown'):
                player.hometown = player_data.get('hometown')
                needs_update = True
            if player_data.get('draft_year') and player.draft_year != player_data.get('draft_year'):
                player.draft_year = player_data.get('draft_year')
                needs_update = True
            if player_data.get('birthdate') and player.birthdate != player_data.get('birthdate'):
                player.birthdate = player_data.get('birthdate')
                needs_update = True
            
            # Update rookie status
            if player.is_rookie != is_rookie:
                player.is_rookie = is_rookie
                needs_update = True
            if player.rookie_season != rookie_season:
                player.rookie_season = rookie_season
                needs_update = True
            if player.seasons_played != seasons_played:
                player.seasons_played = seasons_played
                needs_update = True
            
            if needs_update and not dry_run:
                player.save()
                team_str = f" ({team_name})" if team_name else ""
                self.stdout.write(
                    f'    * Updated player: {player.first_name} {player.last_name} #{player.number or "--"}{team_str}'
                )
            
            return player
            
        except Player.DoesNotExist:
            # Try to find by name match and update with external_id
            try:
                player = Player.objects.get(
                    first_name__iexact=first_name,
                    last_name__iexact=last_name
                )
                # Found by name - update with external_id
                if not player.external_id:
                    player.external_id = external_id
                    if not dry_run:
                        player.save()
                        self.stdout.write(
                            f'    * Updated player with NLL ID: {first_name} {last_name} (ID: {external_id})'
                        )
                return player
                
            except Player.DoesNotExist:
                # Try with just first and last name (ignoring middle)
                if len(name_parts) >= 3:
                    last_name = name_parts[-1]
                    try:
                        player = Player.objects.get(
                            first_name__iexact=first_name,
                            last_name__iexact=last_name
                        )
                        # Found by name - update with external_id
                        if not player.external_id:
                            player.external_id = external_id
                            if not dry_run:
                                player.save()
                                self.stdout.write(
                                    f'    * Updated player with NLL ID: {first_name} {last_name} (ID: {external_id})'
                                )
                        return player
                    except Player.DoesNotExist:
                        pass
                
                # Player not found - create new one
                last_name = ' '.join(name_parts[1:])  # Restore full last name
                
                # Determine position from player data
                if player_data.get('goalie', False):
                    position = 'G'
                elif player_data.get('defense', False):
                    position = 'D'
                elif player_data.get('transition', False):
                    position = 'T'
                else:
                    # Default to offense, or check if they have goalie stats in this game
                    if stat.get('sv', 0) > 0 or stat.get('ga', 0) > 0:
                        position = 'G'
                    else:
                        position = 'O'
                
                if dry_run:
                    num_str = f" #{jersey_number}" if jersey_number is not None else ""
                    team_str = f" ({team_name})" if team_name else ""
                    self.stdout.write(
                        f'    [DRY RUN] Would create new player: {first_name} {last_name}{num_str} ({position}){team_str} with NLL ID: {external_id}'
                    )
                    # Return a mock player object for dry run
                    class MockPlayer:
                        def __init__(self, fname, lname, pos, ext_id, num, team):
                            self.first_name = fname
                            self.last_name = lname
                            self.position = pos
                            self.external_id = ext_id
                            self.number = num
                            self.nll_team = team
                    return MockPlayer(first_name, last_name, position, external_id, jersey_number, team_name)
                
                # Create the new player with NLL stats ID, jersey number, team, and rookie status
                player = Player.objects.create(
                    first_name=first_name,
                    middle_name=middle_name,
                    last_name=last_name,
                    position=position,
                    external_id=external_id,
                    number=jersey_number,
                    nll_team=team_name,
                    shoots=player_data.get('shoots'),
                    height=player_data.get('height'),
                    weight=player_data.get('weight'),
                    hometown=player_data.get('hometown'),
                    draft_year=player_data.get('draft_year'),
                    birthdate=player_data.get('birthdate'),
                    is_rookie=is_rookie,
                    rookie_season=rookie_season,
                    seasons_played=seasons_played,
                )
                
                num_str = f" #{jersey_number}" if jersey_number is not None else ""
                team_str = f" ({team_name})" if team_name else ""
                self.stdout.write(
                    f'    + Created new player: {first_name} {last_name}{num_str} ({position}){team_str} with NLL ID: {external_id}'
                )
                return player
                
            except Player.MultipleObjectsReturned:
                # If multiple players with same name, try to find one without external_id and update it
                player = Player.objects.filter(
                    first_name__iexact=first_name,
                    last_name__iexact=last_name,
                    external_id__isnull=True
                ).first()
                
                if player:
                    player.external_id = external_id
                    if not dry_run:
                        player.save()
                        self.stdout.write(
                            f'    * Updated player with NLL ID: {first_name} {last_name} (ID: {external_id})'
                        )
                    return player
                
                # Otherwise return the first match
                return Player.objects.filter(
                    first_name__iexact=first_name,
                    last_name__iexact=last_name
                ).first()

    def process_schedule(self, data, season_filter, week_filter, dry_run):
        """Process schedule.json to create week and game entries with proper dates"""
        games_created = 0
        games_updated = 0
        
        schedule_data = data.get('schedule', [])
        
        if not schedule_data:
            self.stdout.write(self.style.WARNING('No schedule data found'))
            return {'created': 0, 'updated': 0}
        
        # Build team ID to name mapping
        teams_by_id = {t.get('id'): t.get('team') for t in data.get('teams', [])}
        
        self.stdout.write(f'\nProcessing {len(schedule_data)} scheduled games from {season_filter} season...')
        
        # Group schedule by week and collect dates
        schedule_by_week = {}
        for game in schedule_data:
            if game.get('season') != season_filter:
                continue
            
            week_number = game.get('week', 1)
            is_playoff = game.get('playoffs', False)
            
            if week_number not in schedule_by_week:
                schedule_by_week[week_number] = {
                    'games': [],
                    'dates': [],
                    'start_times': [],
                    'is_playoff': is_playoff
                }
            
            schedule_by_week[week_number]['games'].append(game)
            
            # Parse date to find week boundaries
            date_str = game.get('date') or game.get('dt')
            if date_str:
                try:
                    start_time = datetime.strptime(date_str.strip(), '%b %d, %Y %H:%M:%S')
                    schedule_by_week[week_number]['start_times'].append(pytz.timezone('America/New_York').localize(start_time))
                except (ValueError, TypeError):
                    pass
                try:
                    # Handle format like "Dec 13, 2025 19:00:00"
                    if ' ' in date_str and ':' in date_str:
                        # Remove time component
                        date_str = date_str.split(' ')[0] + ' ' + date_str.split(' ')[1] + ' ' + date_str.split(' ')[2]
                    
                    for fmt in ('%b %d, %Y', '%Y-%m-%d', '%m/%d/%Y'):
                        try:
                            game_date = datetime.strptime(date_str.strip(), fmt).date()
                            schedule_by_week[week_number]['dates'].append(game_date)
                            break
                        except ValueError:
                            continue
                except Exception:
                    pass
        
        # Create or update weeks from schedule
        if not dry_run:
            pt_tz = pytz.timezone('US/Pacific')
            now = datetime.now(pt_tz)
            
            for week_number in sorted(schedule_by_week.keys()):
                week_data = schedule_by_week[week_number]
                game_dates = week_data['dates']
                start_times = week_data['start_times']
                is_playoff = week_data['is_playoff']
                
                if game_dates:
                    start_date = min(game_dates)
                    end_date = max(game_dates)
                else:
                    # Fallback if no dates found
                    start_date = datetime(season_filter, 1, 1).date()
                    end_date = start_date + timedelta(days=6)
                
                # Calculate lock/unlock times
                # Lock time: first game of the week at 7 PM PT (or if game has time, use that)
                lock_time_pt = min(start_times) if start_times else None
                
                # Unlock time: Universal Tuesday at 9 AM PT (same for all weeks)
                # Rosters unlock on Tuesday at 9 AM PT when waivers/trades process
                # Calculate the next Tuesday from today
                today = now.date()
                days_until_tuesday = (1 - today.weekday()) % 7  # 0=Mon, 1=Tue, 6=Sun
                if days_until_tuesday == 0:  # Today is Tuesday
                    days_until_tuesday = 0 if now.hour >= 9 else 7  # If before 9 AM, today at 9 AM; otherwise next Tuesday
                next_tuesday = today + timedelta(days=days_until_tuesday)
                unlock_time_pt = pt_tz.localize(datetime.combine(next_tuesday, datetime.min.time())).replace(hour=9, minute=0)
                
                # Get or create week
                week, created = Week.objects.get_or_create(
                    season=season_filter,
                    week_number=week_number,
                    defaults={
                        'start_date': start_date,
                        'end_date': end_date,
                        'is_playoff': is_playoff,
                        'roster_lock_time': lock_time_pt,
                        'roster_unlock_time': unlock_time_pt
                    }
                )
                
                # Update lock/unlock times if they were None
                if not created and (lock_time_pt and week.roster_lock_time != lock_time_pt or week.roster_unlock_time is None):
                    if lock_time_pt:
                        week.roster_lock_time = lock_time_pt
                    if week.roster_unlock_time is None:
                        week.roster_unlock_time = unlock_time_pt
                    week.save()
                    self.stdout.write(f'  * Updated Week {week_number} lock times')
                
                if created:
                    playoff_str = " (PLAYOFF)" if is_playoff else ""
                    self.stdout.write(f'  + Created Week {week_number}{playoff_str}: {start_date} to {end_date}')
        
        # Create or update games from schedule - deduplicate by home/away/date
        seen_games = set()
        for game in schedule_data:
            if game.get('season') != season_filter:
                continue
            
            week_number = game.get('week', 1)
            
            # Skip if filtering by week
            if week_filter and week_number != week_filter:
                continue
            
            game_id = game.get('id')
            if not game_id:
                continue
                
            date_str = game.get('date') or game.get('dt')
            # Get team IDs from API and convert to names
            home_team_id = game.get('home', 'TBA')
            away_team_id = game.get('away', 'TBA')
            
            # Convert IDs to team names if mapping is available
            # Always prefer team name from mapping, never store numeric IDs
            if str(home_team_id).isdigit():
                home_team = teams_by_id.get(home_team_id)
                if not home_team:
                    # If team name not found, skip this game to avoid data corruption
                    continue
            else:
                home_team = home_team_id
            
            if str(away_team_id).isdigit():
                away_team = teams_by_id.get(away_team_id)
                if not away_team:
                    # If team name not found, skip this game to avoid data corruption
                    continue
            else:
                away_team = away_team_id
            
            # Get scores if available
            home_score = game.get('home_score')
            away_score = game.get('away_score')
            winner_id = game.get('winner')
            loser_id = game.get('loser')
            
            # Convert winner/loser IDs to team names
            winner = teams_by_id.get(winner_id, None) if winner_id and str(winner_id).isdigit() else None
            loser = teams_by_id.get(loser_id, None) if loser_id and str(loser_id).isdigit() else None
            
            # Create a unique key to avoid duplicates
            game_key = str(game_id)
            
            if game_key in seen_games:
                continue
            seen_games.add(game_key)
            
            # Parse game date
            game_date = None
            try:
                if date_str:
                    # Handle format like "Dec 13, 2025 19:00:00"
                    if ' ' in date_str and ':' in date_str:
                        date_str_clean = date_str.split(' ')[0] + ' ' + date_str.split(' ')[1] + ' ' + date_str.split(' ')[2]
                    else:
                        date_str_clean = date_str
                    
                    for fmt in ('%b %d, %Y', '%Y-%m-%d', '%m/%d/%Y'):
                        try:
                            game_date = datetime.strptime(date_str_clean.strip(), fmt).date()
                            break
                        except ValueError:
                            continue
            except (ValueError, TypeError, AttributeError):
                pass
            
            if not dry_run:
                # Get week
                try:
                    week = Week.objects.get(season=season_filter, week_number=week_number)
                except Week.DoesNotExist:
                    continue
                
                # Use game date or week start date as fallback
                if not game_date:
                    game_date = week.start_date
                
                # Try to find existing game first by nll_game_id, then by date + team IDs
                game_obj = None
                created = False
                
                if game_id:
                    game_obj = Game.objects.filter(nll_game_id=str(game_id)).first()
                
                # If not found by nll_game_id, try by date and team names
                if not game_obj:
                    game_obj = Game.objects.filter(
                        date=game_date,
                        home_team=home_team,
                        away_team=away_team,
                    ).first()
                
                if not game_obj:
                    # Create new game
                    try:
                        game_obj = Game(
                            date=game_date,
                            home_team=home_team,
                            away_team=away_team,
                            week=week,
                            nll_game_id=str(game_id) if game_id else None,
                        )
                        created = True
                    except Exception:
                        # If creation fails due to constraint, just skip this game
                        continue
                
                # Update fields
                try:
                    game_obj.week = week
                    game_obj.home_team = home_team
                    game_obj.away_team = away_team
                    if game_id:
                        game_obj.nll_game_id = str(game_id)
                    game_obj.home_score = home_score
                    game_obj.away_score = away_score
                    game_obj.winner = winner
                    game_obj.loser = loser
                    game_obj.save()
                except Exception as e:
                    # Skip if there's a constraint violation
                    if 'unique' in str(e).lower() or 'constraint' in str(e).lower():
                        # Try to find and update the existing game with IDs
                        try:
                            existing = Game.objects.get(date=game_date, home_team=str(home_team_id), away_team=str(away_team_id))
                            existing.home_team = home_team
                            existing.away_team = away_team
                            existing.home_score = home_score
                            existing.away_score = away_score
                            existing.winner = winner
                            existing.loser = loser
                            existing.week = week
                            if game_id:
                                existing.nll_game_id = str(game_id)
                            existing.save()
                            if created:
                                games_created += 1
                            else:
                                games_updated += 1
                        except Exception:
                            pass
                    continue
                
                if created:
                    games_created += 1
                else:
                    games_updated += 1
                
                if created:
                    games_created += 1
                    self.stdout.write(f'  + Created game: {away_team} @ {home_team} on {game_date}')
                else:
                    games_updated += 1
                    # Update nll_game_id if it wasn't set
                    if not game_obj.nll_game_id and game_id:
                        game_obj.nll_game_id = str(game_id)
                        game_obj.save()
            else:
                games_created += 1
                self.stdout.write(f'  [DRY RUN] Would create game: {away_team} @ {home_team} on {game_date}')
        
        return {'created': games_created, 'updated': games_updated}

    def process_game_scores(self, data, season_filter, week_filter, dry_run):
        """Extract scores from games.json and update Game records"""
        games_data = data.get('games', [])
        teams_by_id = {t.get('id'): t.get('team') for t in data.get('teams', [])}
        
        scores_updated = 0
        
        self.stdout.write(f'\nProcessing game scores from games.json for {season_filter} season...')
        
        for game in games_data:
            # Only process games from the target season with scores
            if game.get('season') != season_filter:
                continue
            
            home_score = game.get('home_score')
            away_score = game.get('away_score')
            
            # Skip if no scores available
            if home_score is None or away_score is None:
                continue
            
            game_id = game.get('id')
            home_team_id = game.get('home')
            away_team_id = game.get('away')
            winner_id = game.get('winner')
            loser_id = game.get('loser')
            
            # Convert team IDs to names
            home_team = teams_by_id.get(home_team_id)
            away_team = teams_by_id.get(away_team_id)
            
            # Skip if can't resolve team names
            if not home_team or not away_team:
                continue
            
            # Convert winner/loser IDs to team names
            winner = teams_by_id.get(winner_id) if winner_id and str(winner_id).isdigit() else None
            loser = teams_by_id.get(loser_id) if loser_id and str(loser_id).isdigit() else None
            
            if not dry_run:
                # Try to find game by nll_game_id first
                game_obj = Game.objects.filter(nll_game_id=str(game_id)).first()
                
                # If not found, try by date and team names
                if not game_obj:
                    date_str = game.get('dt')
                    game_date = None
                    try:
                        if date_str:
                            if ' ' in date_str and ':' in date_str:
                                date_str_clean = date_str.split(' ')[0] + ' ' + date_str.split(' ')[1] + ' ' + date_str.split(' ')[2]
                            else:
                                date_str_clean = date_str
                            
                            for fmt in ('%b %d, %Y', '%Y-%m-%d', '%m/%d/%Y'):
                                try:
                                    game_date = datetime.strptime(date_str_clean.strip(), fmt).date()
                                    break
                                except ValueError:
                                    continue
                    except (ValueError, TypeError, AttributeError):
                        pass
                    
                    if game_date:
                        game_obj = Game.objects.filter(
                            date=game_date,
                            home_team=home_team,
                            away_team=away_team,
                        ).first()
                
                # Update game with scores if found
                if game_obj:
                    game_obj.home_score = home_score
                    game_obj.away_score = away_score
                    game_obj.winner = winner
                    game_obj.loser = loser
                    game_obj.nll_game_id = str(game_id)
                    game_obj.save()
                    scores_updated += 1
                    self.stdout.write(f'  ✓ Updated: {away_team} {away_score} @ {home_team} {home_score} (Winner: {winner})')
        
        return {'updated': scores_updated}

