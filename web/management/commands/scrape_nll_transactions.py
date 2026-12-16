"""
Management command to scrape NLL transactions from nll.com
"""
import requests
from django.core.management.base import BaseCommand
from bs4 import BeautifulSoup
import re
from difflib import SequenceMatcher
from datetime import datetime
from web.models import NLLTransaction, Player, PlayerNLLTeam, nll_season_for_date


def scrape_nll_transactions_task():
    """
    Scrape NLL transactions from nll.com using BeautifulSoup
    Returns tuple of (count_saved, scraped_html)
    """
    try:
        # Fetch the transactions page
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        }
        response = requests.get(
            'https://www.nll.com/news/transactions/',
            headers=headers,
            timeout=30
        )
        response.raise_for_status()
        
        html_content = response.text
        soup = BeautifulSoup(html_content, 'html.parser')
        
        transactions_saved = 0
        seen_urls = set()
        
        # Find all h3 tags (dates)
        h3_tags = soup.find_all('h3')
        
        for h3 in h3_tags:
            try:
                # Get the date from h3
                date_text = h3.get_text(strip=True)
                transaction_date = parse_date(date_text)
                
                # Find the next p tags after this h3 (transaction details)
                next_elem = h3.find_next_sibling()
                
                while next_elem and next_elem.name == 'p':
                    # Each p tag contains multiple transactions separated by <br>
                    # Split content by <br> to get individual transactions
                    br_parts = next_elem.decode_contents().split('<br />')
                    
                    for part in br_parts:
                        # Clean up the transaction text
                        transaction_text = BeautifulSoup(part, 'html.parser').get_text(strip=True)
                        
                        if not transaction_text or len(transaction_text) < 15:
                            continue
                        
                        # Skip if doesn't look like a transaction
                        if not any(word in transaction_text.lower() for word in ['have', 'placed', 'released', 'signed', 'traded']):
                            continue
                        
                        # Parse transaction details
                        player_names = extract_player_names(transaction_text)
                        
                        # Only process if we found actual player names
                        if not player_names:
                            continue
                        
                        team_names = extract_team_names(transaction_text)
                        
                        # Save each transaction
                        for player_name in player_names:
                            if not player_name:
                                continue
                            
                            # Classify only the player's sentence so nearby transactions
                            # in the same source paragraph cannot affect its type.
                            player_details = extract_player_details(transaction_text, player_name)
                            transaction_type = extract_transaction_type_for_player(player_details, player_name)
                            
                            # Create unique URL for this transaction
                            url_unique = f"https://www.nll.com/news/transactions/#{transaction_date}_{player_name.replace(' ', '_')}"
                            
                            if url_unique not in seen_urls:
                                seen_urls.add(url_unique)
                                
                                # Get team info
                                from_team, to_team = extract_teams_from_text(
                                    player_details,
                                    extract_team_names(player_details),
                                    transaction_type,
                                )
                                
                                player = find_player(player_name)
                                
                                # Create or get transaction
                                transaction, created = NLLTransaction.objects.get_or_create(
                                    nll_url=url_unique,
                                    player_name=player_name,
                                    transaction_date=transaction_date,
                                    defaults={
                                        'transaction_type': transaction_type,
                                        'from_team': from_team,
                                        'to_team': to_team,
                                        'details': player_details,
                                        'player': player,
                                        'scraped_at': datetime.now(),
                                    }
                                )
                                
                                if created:
                                    transactions_saved += 1
                                else:
                                    update_fields = []
                                    if transaction.transaction_type != transaction_type:
                                        transaction.transaction_type = transaction_type
                                        update_fields.append('transaction_type')
                                    if transaction.from_team != from_team:
                                        transaction.from_team = from_team
                                        update_fields.append('from_team')
                                    if transaction.to_team != to_team:
                                        transaction.to_team = to_team
                                        update_fields.append('to_team')
                                    if not transaction.player and player:
                                        transaction.player = player
                                        update_fields.append('player')
                                    if update_fields:
                                        transaction.save(update_fields=update_fields)

                                if player and to_team and transaction_type in {'traded', 'signed'}:
                                    season = nll_season_for_date(transaction_date)
                                    if transaction_date.month >= 8 and from_team:
                                        PlayerNLLTeam.objects.get_or_create(
                                            player=player,
                                            season=season - 1,
                                            defaults={'nll_team': from_team},
                                        )
                                    PlayerNLLTeam.objects.update_or_create(
                                        player=player,
                                        season=season,
                                        defaults={
                                            'nll_team': to_team,
                                            'source_transaction': transaction,
                                        },
                                    )
                                    current_assignment = PlayerNLLTeam.objects.filter(
                                        player=player,
                                    ).order_by('-season').first()
                                    if current_assignment and player.nll_team != current_assignment.nll_team:
                                        player.nll_team = current_assignment.nll_team
                                        player.save(update_fields=['nll_team'])
                    
                    next_elem = next_elem.find_next_sibling()
            
            except Exception as e:
                continue
        
        # Save HTML for inspection
        with open('transactions_page.html', 'w', encoding='utf-8') as f:
            f.write(html_content)
        
        return transactions_saved, html_content
        
    except Exception as e:
        raise Exception(f'Error during scraping: {str(e)}')


def extract_player_names(transaction_text):
    """Extract player names from transaction text with robust validation"""
    names = []
    
    # Patterns that capture everything between action and next keyword
    patterns = [
        r'placed\s+(.+?)\s+on\s+(?:the|their)',  # "placed X on the..."
        r'released\s+(.+?)\s+from\s+', # "released X from..."
        r'traded\s+(.+?)\s+(?:to|for|with)',  # "traded X to/for/with..."
        r'signed\s+(.+?)(?:\s+(?:on|to|by|to a)|,|\.)',  # "signed X on/to/by..."
        r'waived\s+(.+?)\s+(?:by|on)',  # "waived X by/on..."
        r'(?:have\s+)?(?:reassigned|activated|recalled|released)\s+(.+?)\s+(?:from|to)',  # reassigned/activated
    ]
    
    for pattern in patterns:
        matches = re.findall(pattern, transaction_text, re.IGNORECASE)
        for match in matches:
            # Split by " and " to handle multiple names
            parts = match.split(' and ')
            for part in parts:
                name = clean_and_validate_name(part)
                if name and name not in names:
                    names.append(name)
    
    return names


def find_player(player_name):
    """Match a transaction name to one player without guessing on duplicates."""
    name_parts = player_name.split(maxsplit=1)
    if len(name_parts) != 2:
        return None
    player = Player.objects.filter(
        first_name__iexact=name_parts[0],
        last_name__iexact=name_parts[1],
    ).first()
    if player:
        return player

    surname_matches = list(Player.objects.filter(last_name__iexact=name_parts[1]))
    close_matches = [
        candidate for candidate in surname_matches
        if SequenceMatcher(
            None,
            candidate.first_name.lower(),
            name_parts[0].lower(),
        ).ratio() >= 0.9
    ]
    return close_matches[0] if len(close_matches) == 1 else None


def clean_and_validate_name(name_str):
    """Clean and validate a potential player name"""
    # Strip whitespace
    name = name_str.strip()
    
    # Remove "Practice Player" prefix and similar identifiers
    name = re.sub(r'^practice\s+player\s+', '', name, flags=re.IGNORECASE)
    name = re.sub(r'^injured\s+', '', name, flags=re.IGNORECASE)
    name = re.sub(r'^draft\s+list\s+', '', name, flags=re.IGNORECASE)
    
    # Clean up extra spaces
    name = re.sub(r'\s+', ' ', name).strip()
    
    # Filter out common non-name keywords/phrases
    exclude_words = [
        'the', 'a', 'on', 'to', 'from', 'roster', 'list', 'team', 'by',
        'agreement', 'year', 'rights', 'waiver', 'wire', 'draft', 'injured',
        'coach', 'staff', 'assignable', 'player', 'assign', 'one', 'two',
        'three', 'contract', 'claim', 'trade', 'reassign', 'activate', 'recall'
    ]
    
    name_lower = name.lower()
    if name_lower in exclude_words or any(name_lower == word for word in exclude_words):
        return None
    
    # Must have at least 2 parts (first and last name)
    parts = name.split()
    if len(parts) < 2:
        return None
    
    # Each part should start with uppercase or be a single letter
    for part in parts:
        if not part or not part[0].isupper():
            return None
    
    # Must be reasonable length (not too short, not too long)
    if len(name) < 4 or len(name) > 50:
        return None
    
    # Reject if contains numbers (invalid name)
    if any(char.isdigit() for char in name):
        return None
    
    # Reject if contains special characters (except hyphens and apostrophes which are valid in names)
    if not re.match(r"^[a-zA-Z\s\-\']+$", name):
        return None
    
    # Reject if it looks like a sentence fragment (too many words)
    if len(parts) > 4:
        return None
    
    return name


def extract_team_names(transaction_text):
    """Extract team names from transaction text"""
    # Common NLL team names
    nll_teams = [
        'Albany FireWolves', 'Buffalo Bandits', 'Calgary Roughnecks',
        'Colorado Mammoth', 'Georgia Swarm', 'Halifax Thunderbirds',
        'Las Vegas Desert Dogs', 'New York Knights', 'New York Riptide',
        'Ottawa Titans', 'Philadelphia Wings', 'Rochester Knighthawks',
        'San Diego Seals', 'Saskatchewan Rush', 'Toronto Rock',
        'Vancouver Warriors',
    ]
    
    found_teams = []
    for team in nll_teams:
        if team in transaction_text:
            found_teams.append(team)
    
    return found_teams


def extract_teams_from_text(transaction_text, team_list, transaction_type):
    """Extract from_team and to_team based on context"""
    from_team = ''
    to_team = ''
    transaction_text_lower = transaction_text.lower()
    team_list = sorted(
        team_list,
        key=lambda team: transaction_text_lower.find(team.lower()),
    )
    
    if not team_list:
        return from_team, to_team
    
    # A signing announcement typically names only the club the player joined.
    if transaction_type == 'signed' and len(team_list) == 1:
        return from_team, team_list[0]

    if transaction_type == 'traded':
        team_pattern = '|'.join(re.escape(team) for team in team_list)
        trade_match = re.search(
            rf'(?P<from>{team_pattern}).*?\btraded\b.*?\bto\s+(?P<to>{team_pattern})\b',
            transaction_text,
            re.IGNORECASE,
        )
        if trade_match:
            matched_teams = {
                team.lower(): team
                for team in team_list
            }
            return (
                matched_teams[trade_match.group('from').lower()],
                matched_teams[trade_match.group('to').lower()],
            )

    # First team mentioned is usually the source team for multi-team moves.
    if team_list:
        from_team = team_list[0]
    
    # Second team mentioned is usually the destination
    if len(team_list) > 1:
        to_team = team_list[1]
    
    # Handle "to" or "from" keywords
    if ' to ' in transaction_text and len(team_list) > 1:
        parts = transaction_text.split(' to ')
        if len(parts) >= 2:
            to_team = team_list[-1] if team_list else to_team
    
    return from_team, to_team


def extract_transaction_type_for_player(text, player_name):
    """Extract transaction type specific to a player from the full text"""
    text_lower = text.lower()
    player_lower = player_name.lower()
    
    # Find the player's name in the text and get context around it
    player_index = text_lower.find(player_lower)
    
    if player_index != -1:
        # Get a window of text around the player name (200 chars before and after)
        start = max(0, player_index - 200)
        end = min(len(text), player_index + len(player_name) + 200)
        context_text = text_lower[start:end]
        
        # Check for transaction types in the context around the player's name
        # Prioritize specific patterns with the player name

        if (re.search(r'\b(?:on|to)\s+(?:the\s+)?active roster\b', context_text) and
                any(word in context_text for word in ('placed', 'added', 'activated', 'returned', 'recalled'))):
            return 'activated'

        if ('hold out list' in context_text or 'holdout list' in context_text) and 'placed' in context_text:
            return 'hold_out'
        
        if (('injured reserve' in context_text or 'injured-reserve' in context_text) and
                ('on the injured reserve' in context_text or 'on injured reserve' in context_text) and
                any(word in context_text for word in ('placed', 'added', 'assigned'))):
            return 'injured_reserve'

        if ('physically unable to perform' in context_text or 'pup list' in context_text) and 'placed' in context_text:
            return 'pup'

        if 'retired list' in context_text or 'retirement' in context_text or 'retired' in context_text:
            return 'retired'

        # Active-roster moves take precedence over unrelated signings in a
        # multi-player transaction announcement.
        if ('active roster' in context_text and
                any(word in context_text for word in ('placed', 'added', 'activated', 'returned', 'recalled'))):
            return 'activated'

        # Other transaction types
        if 'traded' in context_text or 'trade' in context_text:
            return 'traded'
        elif 'released' in context_text or 'removed from the active roster' in context_text:
            return 'released'
        elif 'activated' in context_text or 'recalled' in context_text or 'returned' in context_text:
            return 'activated'
        elif 'retired' in context_text or 'retirement' in context_text:
            return 'retired'
        elif 'signed' in context_text or 're-signed' in context_text or 'agreed to terms' in context_text:
            return 'signed'
    
    # Fallback to general extraction
    return extract_transaction_type(text)


def extract_player_details(text, player_name):
    """Extract only the sentence relevant to the specific player from full text"""
    player_lower = player_name.lower()
    
    # Split by period to get separate statements
    statements = text.split('.')
    
    # Find the statement(s) containing this player
    for statement in statements:
        if player_lower in statement.lower():
            # Clean up the statement and return it with period
            cleaned = statement.strip()
            if cleaned:
                return cleaned + '.'
    
    # Fallback: return first 500 chars if we can't find specific statement
    return text[:500]


def extract_transaction_type(text):
    """Extract transaction type from text with more robust pattern matching"""
    text_lower = text.lower()
    
    # Check for different transaction types in order of specificity
    # For placed transactions, check what comes AFTER "placed"
    if (re.search(r'\b(?:on|to)\s+(?:the\s+)?active roster\b', text_lower) and
            any(word in text_lower for word in ('placed', 'added', 'activated', 'returned', 'recalled'))):
        return 'activated'
    if ('hold out list' in text_lower or 'holdout list' in text_lower) and 'placed' in text_lower:
        return 'hold_out'
    if (('injured reserve' in text_lower or 'injured-reserve' in text_lower) and
            ('on the injured reserve' in text_lower or 'on injured reserve' in text_lower) and
            any(word in text_lower for word in ('placed', 'added', 'assigned'))):
        return 'injured_reserve'
    if ('physically unable to perform' in text_lower or 'pup list' in text_lower) and 'placed' in text_lower:
        return 'pup'
    if 'retired list' in text_lower or 'retirement' in text_lower or 'retired' in text_lower:
        return 'retired'
    if 'active roster' in text_lower and any(word in text_lower for word in ('placed', 'added', 'activated', 'returned', 'recalled')):
        return 'activated'
    
    # Check for other activation keywords
    if any(word in text_lower for word in ['activated', 'recalled', 'returned', 'restored to active']):
        return 'activated'
    
    # Other transaction types
    if 'released' in text_lower or 'removed from the active roster' in text_lower:
        return 'released'
    elif 'traded' in text_lower or 'trade' in text_lower:
        return 'traded'
    elif 'retired' in text_lower or 'retirement' in text_lower:
        return 'retired'
    elif 'signed' in text_lower or 're-signed' in text_lower or 'agreed to terms' in text_lower:
        return 'signed'
    else:
        return 'other'


def parse_date(date_str):
    """Parse date string to date object"""
    try:
        if not date_str:
            return datetime.now().date()
        
        # Try common formats
        formats = [
            '%B %d, %Y',      # April 11, 2026
            '%b %d, %Y',      # Apr 11, 2026
            '%m/%d/%Y',
            '%m-%d-%Y',
            '%Y-%m-%d',
        ]
        
        for fmt in formats:
            try:
                return datetime.strptime(date_str.strip(), fmt).date()
            except ValueError:
                continue
        
        return datetime.now().date()
    
    except Exception:
        return datetime.now().date()


class Command(BaseCommand):
    help = 'Scrape NLL transactions from nll.com'

    def add_arguments(self, parser):
        parser.add_argument(
            '--reclassify',
            action='store_true',
            help='Reclassify saved transactions using their details text.',
        )

    def handle(self, *args, **options):
        if options['reclassify']:
            updated_count = 0
            for transaction in NLLTransaction.objects.exclude(details__isnull=True).exclude(details=''):
                transaction_type = extract_transaction_type_for_player(
                    transaction.details,
                    transaction.player_name,
                )
                if transaction.transaction_type != transaction_type:
                    transaction.transaction_type = transaction_type
                    transaction.save(update_fields=['transaction_type'])
                    updated_count += 1
            self.stdout.write(self.style.SUCCESS(f'Reclassified {updated_count} transaction(s).'))
            return

        self.stdout.write(self.style.SUCCESS('Starting NLL transactions scrape...'))
        
        try:
            count, html = scrape_nll_transactions_task()
            self.stdout.write(self.style.SUCCESS(f'Saved {count} new transaction(s) to database'))
            self.stdout.write(self.style.SUCCESS('Saved page HTML to transactions_page.html for inspection'))
            
        except Exception as e:
            self.stdout.write(self.style.ERROR(f'Error during scraping: {str(e)}'))
            import traceback
            self.stdout.write(traceback.format_exc())
