from django.contrib.auth import get_user_model
from django.core.management import call_command
from datetime import date, datetime, timezone
from decimal import Decimal
from io import StringIO
from django.test import TestCase
from django.urls import reverse
from unittest.mock import patch

from .draft_history import archive_draft, archive_rookie_draft
from .models import ChatMessage, Draft, DraftFavorite, DraftHistory, DraftPick, DraftPosition, FantasyTeamOwner, FutureRookiePick, Game, League, NLLTransaction, Player, PlayerGameStat, RookieDraft, RookieDraftPick, Roster, Team, Trade, WaiverClaim, Week
from .tasks import create_future_rookie_picks, create_rookie_draft
from .tasks import send_password_reset_email
from .tasks import fetch_nll_stats_task
from .tasks import update_current_week_for_season
from .tasks import unlock_rosters_and_process_transactions


class RosterSeasonTests(TestCase):
	def test_no_games_week_stays_visible_until_tuesday(self):
		from .views import pending_bye_week
		week = Week.objects.create(season=2027, week_number=3, start_date=date(2026, 12, 11), end_date=date(2026, 12, 13))
		self.assertEqual(pending_bye_week(2027, datetime(2026, 12, 12, 1, tzinfo=timezone.utc)), week)
		self.assertEqual(pending_bye_week(2027, datetime(2026, 12, 14, 18, tzinfo=timezone.utc)), week)
		self.assertEqual(pending_bye_week(2027, datetime(2026, 12, 15, 16, 59, tzinfo=timezone.utc)), week)
		self.assertIsNone(pending_bye_week(2027, datetime(2026, 12, 15, 17, tzinfo=timezone.utc)))

	def test_pages_transition_and_standings_settle_after_tuesday_task(self):
		user = get_user_model().objects.create_user(username="weekly-viewer")
		league = League.objects.create(name="Weekly Transition League", commissioner=user, season=2027, league_type="redraft")
		team = Team.objects.create(name="Weekly Team", league=league, season_year=2027)
		opponent = Team.objects.create(name="Weekly Opponent", league=league, season_year=2027)
		FantasyTeamOwner.objects.create(user=user, team=team)
		Week.objects.create(season=2027, week_number=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 28), roster_lock_time=datetime(2026, 11, 28, 0, 30, tzinfo=timezone.utc), waivers_processed_at=datetime(2026, 12, 1, 17, tzinfo=timezone.utc))
		week = Week.objects.create(season=2027, week_number=2, start_date=date(2026, 12, 4), end_date=date(2026, 12, 5), roster_lock_time=datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc))
		Week.objects.create(season=2027, week_number=3, start_date=date(2026, 12, 11), end_date=date(2026, 12, 13))
		player = Player.objects.create(first_name="Weekly", last_name="Scorer", position=Player.Position.OFFENCE)
		Roster.objects.create(league=league, team=team, player=player, season=2027, week_added=1)
		game = Game.objects.create(week=week, date=week.start_date, home_team="Home", away_team="Away", home_score=10, away_score=9)
		PlayerGameStat.objects.create(player=player, game=game, goals=3)
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		schedule = [[(team.id, opponent.id)], [(team.id, opponent.id)], []]
		with patch("web.views.get_cached_schedule", return_value=schedule):
			for moment in (datetime(2026, 12, 5, 1, tzinfo=timezone.utc), datetime(2026, 12, 7, 18, tzinfo=timezone.utc), datetime(2026, 12, 8, 17, tzinfo=timezone.utc)):
				with self.subTest(moment=moment), patch("django.utils.timezone.now", return_value=moment):
					self.assertEqual(self.client.get(reverse("team_detail", args=[team.id])).context["week_range"], [2])
					matchups = self.client.get(reverse("matchups"))
					self.assertEqual(matchups.context["selected_week_number"], 2)
					self.assertEqual(matchups.context["selected_week"]["games"][0]["home_result"], "")
					standings = self.client.get(reverse("standings")).context["league_standings"][0]["standings"]
					self.assertEqual(next(row for row in standings if row["team"] == team)["games"], 1)
					self.assertEqual(self.client.get(reverse("matchups"), {"week": 1}).context["selected_week_number"], 1)
			with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 8, 17, 1, tzinfo=timezone.utc)):
				unlock_rosters_and_process_transactions.run()
				self.assertEqual(self.client.get(reverse("team_detail", args=[team.id])).context["week_range"], [3])
				self.assertEqual(self.client.get(reverse("matchups")).context["selected_week_number"], 3)
				standings = self.client.get(reverse("standings")).context["league_standings"][0]["standings"]
				self.assertEqual(next(row for row in standings if row["team"] == team)["games"], 2)

	def test_team_page_remains_on_week_until_tuesday_processing(self):
		user = get_user_model().objects.create_user(username="display-week-owner")
		league = League.objects.create(name="Display Week League", commissioner=user, season=2027)
		team = Team.objects.create(name="Display Week Team", league=league, season_year=2027)
		Week.objects.create(season=2027, week_number=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 28), roster_lock_time=datetime(2026, 11, 28, 0, 30, tzinfo=timezone.utc), waivers_processed_at=datetime(2026, 12, 1, 17, tzinfo=timezone.utc))
		Week.objects.create(season=2027, week_number=2, start_date=date(2026, 12, 4), end_date=date(2026, 12, 6), roster_lock_time=datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc))
		Week.objects.create(season=2027, week_number=3, start_date=date(2026, 12, 11), end_date=date(2026, 12, 13))
		with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 5, 1, tzinfo=timezone.utc)):
			response = self.client.get(reverse("team_detail", args=[team.id]))
		self.assertEqual(response.context["week_range"], [2])

	def test_unprocessed_accepted_trade_keeps_rosters_locked(self):
		user = get_user_model().objects.create_user(username="invalid-trade-owner")
		league = League.objects.create(name="Trade League", commissioner=user, season=2027, league_type="redraft")
		first_team = Team.objects.create(name="First Trade Team", league=league, season_year=2027)
		second_team = Team.objects.create(name="Second Trade Team", league=league, season_year=2027)
		Trade.objects.create(league=league, proposing_team=first_team, receiving_team=second_team, status=Trade.Status.ACCEPTED)
		week = Week.objects.create(season=2027, week_number=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 28), roster_lock_time=datetime(2026, 11, 28, 0, 30, tzinfo=timezone.utc))
		game = Game.objects.create(week=week, date=week.start_date, home_team="Home", away_team="Away", home_score=10, away_score=9)
		player = Player.objects.create(first_name="Game", last_name="Player", position=Player.Position.OFFENCE)
		PlayerGameStat.objects.create(player=player, game=game)
		Week.objects.create(season=2027, week_number=2, start_date=date(2026, 12, 4), end_date=date(2026, 12, 5), roster_lock_time=datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc))
		with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 1, 17, tzinfo=timezone.utc)), patch.object(unlock_rosters_and_process_transactions, "retry", side_effect=RuntimeError("retry")):
			with self.assertRaisesRegex(RuntimeError, "retry"):
				unlock_rosters_and_process_transactions.run()
		week.refresh_from_db()
		self.assertIsNone(week.waivers_processed_at)

	def test_locked_player_add_routes_to_waivers(self):
		user = get_user_model().objects.create_user(username="locked-owner")
		league = League.objects.create(name="Locked League", commissioner=user, season=2027, league_type="redraft", use_waivers=True)
		team = Team.objects.create(name="Locked Team", league=league, season_year=2027)
		FantasyTeamOwner.objects.create(user=user, team=team)
		player = Player.objects.create(first_name="Available", last_name="Player", position=Player.Position.OFFENCE)
		week = Week.objects.create(season=2027, week_number=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 28), roster_lock_time=datetime(2026, 11, 28, 0, 30, tzinfo=timezone.utc))
		Week.objects.create(season=2027, week_number=2, start_date=date(2026, 12, 4), end_date=date(2026, 12, 5), roster_lock_time=datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc))
		self.client.force_login(user)
		with patch("django.utils.timezone.now", return_value=datetime(2026, 11, 29, 12, tzinfo=timezone.utc)):
			response = self.client.post(reverse("assign_player", args=[team.id]), {"action": "add", "player_id": player.id})
			self.assertRedirects(response, reverse("submit_waiver_claim", args=[team.id]), fetch_redirect_response=False)
			self.client.post(reverse("submit_waiver_claim", args=[team.id]), {"player_id": player.id})
		self.assertTrue(WaiverClaim.objects.filter(team=team, player_to_add=player, week=week, status=WaiverClaim.Status.PENDING).exists())
		self.assertFalse(Roster.objects.filter(team=team, player=player).exists())

	def test_schedule_import_uses_first_game_eastern_time(self):
		from .management.commands.fetch_nll_stats import Command
		week = Week.objects.create(season=2027, week_number=2, start_date=date(2026, 12, 4), end_date=date(2026, 12, 5), roster_lock_time=datetime(2026, 12, 5, 3, tzinfo=timezone.utc))
		data = {"schedule": [
			{"season": 2027, "week": 2, "id": 1, "dt": "Dec 4, 2026 18:30:00", "home": "Halifax", "away": "Calgary"},
			{"season": 2027, "week": 2, "id": 2, "dt": "Dec 4, 2026 20:00:00", "home": "Toronto", "away": "Buffalo"},
		], "teams": []}
		command = Command(stdout=StringIO())
		command.process_schedule(data, 2027, None, False)
		week.refresh_from_db()
		self.assertEqual(week.roster_lock_time, datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc))

	def test_tuesday_processes_claim_before_opening_rosters(self):
		user = get_user_model().objects.create_user(username="waiver-owner")
		league = League.objects.create(name="Waiver League", commissioner=user, season=2027, league_type="redraft", use_waivers=True)
		team = Team.objects.create(name="Waiver Team", league=league, season_year=2027, waiver_priority=1)
		player = Player.objects.create(first_name="Waiver", last_name="Target", position=Player.Position.OFFENCE)
		week = Week.objects.create(season=2027, week_number=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 28), roster_lock_time=datetime(2026, 11, 28, 0, 30, tzinfo=timezone.utc))
		next_week = Week.objects.create(season=2027, week_number=2, start_date=date(2026, 12, 4), end_date=date(2026, 12, 5), roster_lock_time=datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc), roster_unlock_time=datetime(2026, 12, 1, 17, tzinfo=timezone.utc))
		game = Game.objects.create(week=week, date=week.start_date, home_team="Home", away_team="Away", home_score=10, away_score=9)
		PlayerGameStat.objects.create(player=player, game=game)
		claim = WaiverClaim.objects.create(league=league, team=team, player_to_add=player, week=week, priority=1)
		with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 1, 17, tzinfo=timezone.utc)):
			self.assertTrue(next_week.is_locked())
			unlock_rosters_and_process_transactions.run()
			self.assertFalse(next_week.is_locked())
			with patch("django.core.management.call_command") as command:
				unlock_rosters_and_process_transactions.run()
				command.assert_not_called()
		claim.refresh_from_db()
		self.assertEqual(claim.status, WaiverClaim.Status.SUCCESSFUL)
		self.assertTrue(Roster.objects.filter(team=team, player=player, season=2027, week_added=2).exists())

	def test_waivers_are_not_processed_before_tuesday_morning(self):
		with patch("web.tasks.timezone.now", return_value=datetime(2026, 12, 1, 16, tzinfo=timezone.utc)), patch("django.core.management.call_command") as command:
			unlock_rosters_and_process_transactions.run()
			command.assert_not_called()

	def test_failed_waiver_processing_does_not_open_rosters(self):
		user = get_user_model().objects.create_user(username="failed-waiver-owner")
		League.objects.create(name="Failed Waiver League", commissioner=user, season=2027)
		week = Week.objects.create(season=2027, week_number=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 28), roster_lock_time=datetime(2026, 11, 28, 0, 30, tzinfo=timezone.utc))
		game = Game.objects.create(week=week, date=week.start_date, home_team="Home", away_team="Away", home_score=10, away_score=9)
		player = Player.objects.create(first_name="Game", last_name="Player", position=Player.Position.OFFENCE)
		PlayerGameStat.objects.create(player=player, game=game)
		with patch("web.tasks.timezone.now", return_value=datetime(2026, 12, 1, 17, tzinfo=timezone.utc)), patch("django.core.management.call_command", side_effect=RuntimeError("waivers failed")), patch.object(unlock_rosters_and_process_transactions, "retry", side_effect=RuntimeError("retry")):
			with self.assertRaisesRegex(RuntimeError, "retry"):
				unlock_rosters_and_process_transactions.run()
		week.refresh_from_db()
		self.assertIsNone(week.waivers_processed_at)

	def test_missing_game_stats_prevents_tuesday_settlement(self):
		user = get_user_model().objects.create_user(username="missing-stats-owner")
		League.objects.create(name="Missing Stats League", commissioner=user, season=2027)
		week = Week.objects.create(season=2027, week_number=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 28), roster_lock_time=datetime(2026, 11, 28, 0, 30, tzinfo=timezone.utc))
		Game.objects.create(week=week, date=week.start_date, home_team="Home", away_team="Away", home_score=10, away_score=9)
		with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 1, 17, tzinfo=timezone.utc)), patch("django.core.management.call_command") as command, patch.object(unlock_rosters_and_process_transactions, "retry", side_effect=RuntimeError("retry")):
			with self.assertRaisesRegex(RuntimeError, "retry"):
				unlock_rosters_and_process_transactions.run()
			command.assert_not_called()
		week.refresh_from_db()
		self.assertIsNone(week.waivers_processed_at)

	def test_locked_week_stays_closed_until_waivers_finish(self):
		first = Week.objects.create(season=2027, week_number=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 28), roster_lock_time=datetime(2026, 11, 28, 0, 30, tzinfo=timezone.utc))
		next_week = Week.objects.create(season=2027, week_number=2, start_date=date(2026, 12, 4), end_date=date(2026, 12, 5), roster_lock_time=datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc))
		with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 1, 17, tzinfo=timezone.utc)):
			self.assertTrue(next_week.is_locked())
			first.waivers_processed_at = datetime(2026, 12, 1, 17, 1, tzinfo=timezone.utc)
			first.save(update_fields=["waivers_processed_at"])
			self.assertFalse(next_week.is_locked())
		with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc)):
			self.assertTrue(next_week.is_locked())

	def test_roster_availability_uses_league_season(self):
		user = get_user_model().objects.create_user(username="roster-season")
		league = League.objects.create(name="Renewed League", commissioner=user, season=2027)
		team = Team.objects.create(name="Renewed Team", league=league, season_year=2027)
		Week.objects.create(season=2027, week_number=2, start_date=date(2026, 12, 4), end_date=date(2026, 12, 5), roster_unlock_time=datetime(2026, 12, 1, 17, tzinfo=timezone.utc), roster_lock_time=datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc))

		with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 2, 20, tzinfo=timezone.utc)):
			self.assertTrue(team.can_make_roster_changes()[0])

	def test_current_week_update_does_not_skip_to_future_weeks(self):
		user = get_user_model().objects.create_user(username="week-season")
		league = League.objects.create(name="Current Week League", commissioner=user, season=2027)
		current_week = Week.objects.create(season=2027, week_number=2, start_date=date(2026, 12, 4), end_date=date(2026, 12, 5), roster_unlock_time=datetime(2026, 12, 1, 17, tzinfo=timezone.utc), roster_lock_time=datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc))
		Week.objects.create(season=2027, week_number=4, start_date=date(2026, 12, 18), end_date=date(2026, 12, 19), roster_unlock_time=datetime(2026, 12, 1, 17, tzinfo=timezone.utc), roster_lock_time=datetime(2026, 12, 18, 23, 30, tzinfo=timezone.utc))

		with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 2, 20, tzinfo=timezone.utc)):
			update_current_week_for_season(2027)
		league.refresh_from_db()
		self.assertEqual(league.current_week_id, current_week.id)


class StatsScheduleTests(TestCase):
	@patch("django.core.management.call_command")
	@patch("web.tasks.timezone.now")
	def test_stats_fetch_uses_season_ending_year(self, mock_now, mock_command):
		for moment, season in (
			(datetime(2026, 11, 28, tzinfo=timezone.utc), 2027),
			(datetime(2026, 12, 1, tzinfo=timezone.utc), 2027),
			(datetime(2027, 1, 4, tzinfo=timezone.utc), 2027),
		):
			with self.subTest(moment=moment):
				mock_now.return_value = moment
				fetch_nll_stats_task.run()
				mock_command.assert_called_with("fetch_nll_stats", season=season)


class TransactionClassificationTests(TestCase):
	def test_holdout_moves_follow_destination(self):
		from .management.commands.scrape_nll_transactions import extract_transaction_type, extract_transaction_type_for_player
		for text, expected in (
			("The Saskatchewan Rush have placed Matt Hossack on the Active Roster from the Short Term Hold Out List.", "activated"),
			("The Saskatchewan Rush have placed Matt Hossack on the Short Term Hold Out List from the Active Roster.", "hold_out"),
		):
			with self.subTest(expected=expected):
				self.assertEqual(extract_transaction_type(text), expected)
				self.assertEqual(extract_transaction_type_for_player(text, "Matt Hossack"), expected)

	def test_return_from_holdout_clears_ir_status(self):
		from .management.commands.scrape_nll_transactions import extract_transaction_type_for_player
		Week.objects.create(season=2027, week_number=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 29))
		player = Player.objects.create(first_name="Matt", last_name="Hossack", position=Player.Position.DEFENCE)
		NLLTransaction.objects.create(player=player, player_name="Matt Hossack", transaction_type="hold_out", transaction_date=date(2026, 11, 20))
		text = "The Saskatchewan Rush have placed Matt Hossack on the Active Roster from the Short Term Hold Out List."
		NLLTransaction.objects.create(player=player, player_name="Matt Hossack", transaction_type=extract_transaction_type_for_player(text, "Matt Hossack"), transaction_date=date(2026, 11, 28), details=text)
		self.assertFalse(Player.objects.get(pk=player.pk).is_on_injured_reserve)
		response = self.client.get(reverse("player_detail_modal", args=[player.pk]))
		self.assertFalse(response.json()["player"]["is_on_ir"])


class RetirementStatusTests(TestCase):
	def test_retired_player_remains_visible_with_badges(self):
		from bs4 import BeautifulSoup
		user = get_user_model().objects.create_user(username="retirement-owner")
		league = League.objects.create(name="Retirement League", commissioner=user, season=2027)
		team = Team.objects.create(name="Retirement Team", league=league, season_year=2027)
		Team.objects.create(name="Other Team", league=league, season_year=2027)
		FantasyTeamOwner.objects.create(user=user, team=team)
		Week.objects.create(season=2027, week_number=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 29))
		player = Player.objects.create(first_name="Matt", last_name="Vinc", position=Player.Position.GOALIE)
		Roster.objects.create(league=league, team=team, player=player, season=2027, week_added=1)
		NLLTransaction.objects.create(player_name="Matt Vinc", transaction_type="retired", transaction_date=date(2026, 11, 28))
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		for url, params in ((reverse("players"), {}), (reverse("team_detail", args=[team.id]), {}), (reverse("matchups"), {"week": 1})):
			with self.subTest(url=url):
				response = self.client.get(url, params)
				self.assertEqual(response.status_code, 200)
				soup = BeautifulSoup(response.content, "html.parser")
				self.assertIsNotNone(soup.find("span", title="Retired", string="RET"))
		response = self.client.get(reverse("player_detail_modal", args=[player.id]))
		self.assertTrue(response.json()["player"]["is_retired"])

	def test_retirement_status_uses_latest_relevant_event(self):
		player = Player.objects.create(first_name="Matt", last_name="Vinc", position=Player.Position.GOALIE)
		NLLTransaction.objects.create(player_name="Matt Vinc", transaction_type="retired", transaction_date=date(2026, 8, 21))
		self.assertTrue(Player.objects.with_retirement_status().get(pk=player.pk).is_retired)
		self.assertTrue(Player.objects.get(pk=player.pk).is_retired)
		NLLTransaction.objects.create(player=player, player_name="Matt Vinc", transaction_type="signed", transaction_date=date(2027, 1, 1))
		self.assertFalse(Player.objects.with_retirement_status().get(pk=player.pk).is_retired)
		self.assertFalse(Player.objects.get(pk=player.pk).is_retired)


class DefaultScoringTests(TestCase):
	def test_new_league_uses_default_goalie_scoring(self):
		league = League(name="Default Scoring League")

		self.assertEqual(league.scoring_goalie_saves, Decimal("0.75"))
		self.assertEqual(league.scoring_goalie_goals_against, Decimal("-1.00"))

	def test_about_page_shows_default_goalie_scoring(self):
		response = self.client.get(reverse("about"))

		self.assertContains(response, ">+0.75</dd>")
		self.assertContains(response, ">-1</dd>")


class PasswordResetEmailTests(TestCase):
	def test_password_reset_task_raises_when_email_delivery_fails(self):
		user = get_user_model().objects.create_user(
			username="reset-user",
			email="reset@example.com",
			password="test-password",
		)

		with patch("django.core.mail.send_mail", side_effect=RuntimeError("mail unavailable")):
			with self.assertRaisesRegex(RuntimeError, "mail unavailable"):
				send_password_reset_email.run(user.id, "uid", "token")


class AdminPasswordTests(TestCase):
	def test_login_does_not_offer_email_password_reset(self):
		response = self.client.get(reverse("login"))
		self.assertNotContains(response, "Forgot your password?")

	def test_admin_can_change_user_password(self):
		admin = get_user_model().objects.create_superuser(username="test-admin", password="old-admin-password")
		user = get_user_model().objects.create_user(username="test-user", password="old-user-password")
		self.client.force_login(admin)
		url = reverse("fantasy_admin:auth_user_password_change", args=[user.pk])
		response = self.client.get(reverse("fantasy_admin:auth_user_change", args=[user.pk]))
		self.assertContains(response, 'href="../password/"')
		response = self.client.post(url, {"password1": "New-secure-password-2027!", "password2": "New-secure-password-2027!"})
		self.assertEqual(response.status_code, 302)
		user.refresh_from_db()
		self.assertTrue(user.check_password("New-secure-password-2027!"))
		self.assertNotEqual(user.password, "New-secure-password-2027!")

	def test_regular_user_cannot_change_another_password_in_admin(self):
		user = get_user_model().objects.create_user(username="regular-user", password="test-password")
		target = get_user_model().objects.create_user(username="target-user", password="old-target-password")
		self.client.force_login(user)
		url = reverse("fantasy_admin:auth_user_password_change", args=[target.pk])
		self.client.post(url, {"password1": "New-secure-password-2027!", "password2": "New-secure-password-2027!"})
		target.refresh_from_db()
		self.assertTrue(target.check_password("old-target-password"))

	def test_staff_without_user_permission_cannot_change_password(self):
		staff = get_user_model().objects.create_user(username="limited-staff", password="test-password", is_staff=True)
		target = get_user_model().objects.create_user(username="staff-target", password="old-target-password")
		self.client.force_login(staff)
		url = reverse("fantasy_admin:auth_user_password_change", args=[target.pk])
		response = self.client.post(url, {"password1": "New-secure-password-2027!", "password2": "New-secure-password-2027!"})
		self.assertEqual(response.status_code, 403)
		target.refresh_from_db()
		self.assertTrue(target.check_password("old-target-password"))


class RegistrationTests(TestCase):
	def test_registration_page_reminds_users_to_save_credentials(self):
		response = self.client.get(reverse("register"))

		self.assertContains(response, "Please save your username and password in a secure place.")


class DynastyStartupDraftTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_user(
			username="commissioner",
			password="test-password",
		)
		self.client.force_login(self.user)

	def test_new_dynasty_league_requires_a_startup_draft(self):
		response = self.client.post(reverse("league_create"), {
			"name": "New Dynasty League",
			"description": "",
			"max_teams": 4,
			"roster_format": "bestball",
			"league_type": "dynasty",
		})

		self.assertRedirects(response, reverse("league_detail", args=[League.objects.get(name="New Dynasty League").id]))
		league = League.objects.get(name="New Dynasty League")
		self.assertFalse(league.startup_draft_completed)

	def test_rookie_draft_is_blocked_until_startup_draft_completes(self):
		league = League.objects.create(
			name="Pending Startup League",
			commissioner=self.user,
			startup_draft_completed=False,
		)

		self.assertIsNone(create_rookie_draft(league.id, league.season))

	def test_startup_draft_uses_the_regular_all_player_draft(self):
		league = League.objects.create(
			name="Full Startup League",
			commissioner=self.user,
			league_type="dynasty",
			max_teams=4,
			roster_size=14,
			startup_draft_completed=False,
		)
		Team.objects.bulk_create([
			Team(name=f"Team {number}", league=league, season_year=league.season)
			for number in range(1, 5)
		])
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()

		response = self.client.post(reverse("create_draft_preview"), {
			"order_type": Draft.DraftOrderType.RANDOM,
			"draft_style": Draft.DraftStyle.SNAKE,
		})

		self.assertRedirects(response, reverse("draft_room"))
		draft = Draft.objects.get(league=league)
		self.assertEqual(draft.draft_type, Draft.DraftType.STARTUP)
		self.assertEqual(draft.total_rounds, league.roster_size)

	def test_startup_draft_preview_can_be_created_before_league_is_full(self):
		league = League.objects.create(
			name="Partial Startup League",
			commissioner=self.user,
			league_type="dynasty",
			max_teams=4,
			startup_draft_completed=False,
		)
		Team.objects.create(name="Only Team", league=league, season_year=league.season)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()

		response = self.client.post(reverse("create_draft_preview"), {
			"order_type": Draft.DraftOrderType.RANDOM,
			"draft_style": Draft.DraftStyle.SNAKE,
		})

		self.assertRedirects(response, reverse("draft_room"), fetch_redirect_response=False)
		self.assertTrue(Draft.objects.filter(league=league).exists())

	def test_startup_draft_has_separate_settings_page(self):
		league = League.objects.create(
			name="Startup Settings League",
			commissioner=self.user,
			league_type="dynasty",
			startup_draft_completed=False,
		)
		draft = Draft.objects.create(
			league=league,
			draft_type=Draft.DraftType.STARTUP,
			total_rounds=14,
		)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()

		response = self.client.get(reverse("startup_draft_settings"))
		self.assertContains(response, "Start Up Draft Settings")
		self.assertNotContains(response, "Configure Future Rookie Picks")

		response = self.client.post(reverse("startup_draft_settings"), {
			"total_rounds": 16,
			"draft_style": Draft.DraftStyle.LINEAR,
			"draft_order_type": Draft.DraftOrderType.MANUAL,
		})
		self.assertRedirects(response, reverse("draft_room"), fetch_redirect_response=False)
		draft.refresh_from_db()
		self.assertEqual(draft.total_rounds, 16)
		self.assertEqual(draft.draft_style, Draft.DraftStyle.LINEAR)
		self.assertEqual(draft.draft_order_type, Draft.DraftOrderType.MANUAL)

	def test_incomplete_league_cannot_activate_a_draft_preview(self):
		league = League.objects.create(
			name="Incomplete Draft League",
			commissioner=self.user,
			max_teams=4,
		)
		team = Team.objects.create(name="Only Team", league=league, season_year=league.season)
		Draft.objects.create(league=league, total_rounds=1)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()

		response = self.client.post(reverse("set_draft_order"), {
			"team_order": f"[{team.id}]",
			"activate": "true",
		})

		self.assertEqual(response.status_code, 400)
		self.assertIn("must be full", response.json()["error"])
		self.assertFalse(Draft.objects.get(league=league).is_active)

	def test_commissioner_can_reset_dynasty_league_for_a_new_startup_draft(self):
		league = League.objects.create(
			name="Restart Dynasty League",
			commissioner=self.user,
			league_type="dynasty",
			startup_draft_completed=True,
		)
		team = Team.objects.create(name="Restart Team", league=league, season_year=league.season)
		FantasyTeamOwner.objects.create(user=self.user, team=team)
		player = Player.objects.create(first_name="Reset", last_name="Player", position="O")
		roster = Roster.objects.create(team=team, player=player, league=league, season=league.season)
		Draft.objects.create(league=league, completed=True)

		response = self.client.post(reverse("reset_dynasty_for_startup_draft", args=[league.id]))

		self.assertRedirects(response, reverse("draft_room"), fetch_redirect_response=False)
		league.refresh_from_db()
		roster.refresh_from_db()
		self.assertFalse(league.startup_draft_completed)
		self.assertTrue(league.draft_locked)
		self.assertEqual(roster.week_dropped, 0)
		self.assertFalse(Draft.objects.filter(league=league).exists())


class LeagueNavigationTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_user(username="navigation-user", password="test-password")
		self.league = League.objects.create(name="Navigation League", commissioner=self.user)
		team = Team.objects.create(name="Navigation Team", league=self.league, season_year=self.league.season)
		FantasyTeamOwner.objects.create(user=self.user, team=team)
		self.client.force_login(self.user)

	def test_home_exits_the_selected_league(self):
		session = self.client.session
		session["selected_league_id"] = self.league.id
		session.save()

		response = self.client.get(reverse("home"))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Welcome to NLL Fantasy")
		self.assertNotIn("selected_league_id", self.client.session)

	def test_league_list_exits_the_selected_league(self):
		session = self.client.session
		session["selected_league_id"] = self.league.id
		session.save()

		response = self.client.get(reverse("league_list"))

		self.assertEqual(response.status_code, 200)
		self.assertNotIn("selected_league_id", self.client.session)
		self.assertContains(response, reverse("select_league", args=[self.league.id]))

	def test_selecting_a_league_enters_its_team_view(self):
		response = self.client.get(reverse("select_league", args=[self.league.id]))

		self.assertRedirects(response, reverse("my_team"), fetch_redirect_response=False)
		self.assertEqual(self.client.session["selected_league_id"], self.league.id)

	def test_settings_header_shows_league_code(self):
		response = self.client.get(reverse("league_settings", args=[self.league.id]))

		self.assertContains(response, f"Code: {self.league.unique_id}")

	def test_private_full_league_can_be_found_by_join_code(self):
		other_user = get_user_model().objects.create_user(username="private-commissioner", password="test-password")
		private_league = League.objects.create(
			name="Private Code League",
			commissioner=other_user,
			is_public=False,
			max_teams=2,
		)
		Team.objects.create(name="Private Team 1", league=private_league, season_year=private_league.season)
		Team.objects.create(name="Private Team 2", league=private_league, season_year=private_league.season)

		response = self.client.get(reverse("league_list"), {
			"search": private_league.unique_id.lower(),
			"search_type": "code",
		})

		self.assertContains(response, private_league.name)
		self.assertContains(response, "League Full")

	def test_commissioner_can_delete_league_from_operations(self):
		team = Team.objects.get(league=self.league)
		archive = DraftHistory.objects.create(
			league=self.league,
			draft_type=DraftHistory.DraftType.REDRAFT,
			season_year=self.league.season,
			total_rounds=1,
			source_model="Draft",
			source_draft_id=1,
			results=[],
		)
		session = self.client.session
		session["selected_league_id"] = self.league.id
		session.save()

		response = self.client.get(reverse("league_settings_section", args=[self.league.id, "operations"]))

		self.assertContains(response, reverse("delete_league", args=[self.league.id]))
		response = self.client.post(reverse("delete_league", args=[self.league.id]))

		self.assertRedirects(response, reverse("league_list"))
		self.assertFalse(League.objects.filter(id=self.league.id).exists())
		self.assertFalse(Team.objects.filter(id=team.id).exists())
		self.assertFalse(FantasyTeamOwner.objects.filter(user=self.user).exists())
		self.assertFalse(DraftHistory.objects.filter(id=archive.id).exists())
		self.assertTrue(get_user_model().objects.filter(id=self.user.id).exists())
		self.assertNotIn("selected_league_id", self.client.session)

	def test_delete_confirmation_discards_stale_activity_messages(self):
		Draft.objects.create(league=self.league)
		session = self.client.session
		session["selected_league_id"] = self.league.id
		session.save()

		self.client.post(reverse("cancel_draft"))
		response = self.client.get(reverse("delete_league", args=[self.league.id]))

		self.assertNotContains(response, "Draft cancelled.")
		self.assertContains(response, 'id="delete-confirmation-modal"')
		self.assertContains(response, "Are you absolutely sure?")

	def test_operations_lists_member_removal_for_commissioner_only(self):
		member = get_user_model().objects.create_user(username="removal-member", password="test-password")
		member_team = Team.objects.create(
			name="Removal Member Team",
			league=self.league,
			season_year=self.league.season,
		)
		FantasyTeamOwner.objects.create(user=member, team=member_team)

		response = self.client.get(reverse("league_settings_section", args=[self.league.id, "operations"]))

		self.assertContains(response, "Manage Members")
		self.assertContains(response, reverse("remove_team_from_league", args=[self.league.id, member_team.id]))

		self.client.force_login(member)
		response = self.client.get(reverse("league_settings_section", args=[self.league.id, "operations"]))

		self.assertNotContains(response, "Manage Members")


class RenewedLeagueRepairTests(TestCase):
	def test_repair_restores_missing_current_season_teams_and_priorities(self):
		commissioner = get_user_model().objects.create_user(username="renewal-commissioner")
		member = get_user_model().objects.create_user(username="renewal-member")
		league = League.objects.create(
			name="Partially Renewed League",
			commissioner=commissioner,
			season=2027,
		)
		commissioner_team = Team.objects.create(
			name="Commissioner Team", league=league, season_year=2026, waiver_priority=2,
		)
		member_team = Team.objects.create(
			name="Member Team", league=league, season_year=2026, waiver_priority=1,
		)
		FantasyTeamOwner.objects.create(user=commissioner, team=commissioner_team)
		FantasyTeamOwner.objects.create(user=member, team=member_team)
		Team.objects.create(
			name="Commissioner Team", league=league, season_year=2027, waiver_priority=0,
		)

		call_command("repair_active_league_teams", league_id=league.id)

		teams = Team.objects.filter(league=league, season_year=2027).order_by("waiver_priority")
		self.assertEqual(list(teams.values_list("name", flat=True)), ["Member Team", "Commissioner Team"])
		self.assertEqual(list(teams.values_list("waiver_priority", flat=True)), [1, 2])
		self.assertTrue(FantasyTeamOwner.objects.filter(user=member, team__season_year=2027).exists())


class DraftHistoryTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_user(username="history-user", password="test-password")
		self.league = League.objects.create(name="Draft Archive League", commissioner=self.user)
		self.team = Team.objects.create(name="Archive Team", league=self.league, season_year=self.league.season)
		FantasyTeamOwner.objects.create(user=self.user, team=self.team)
		self.player = Player.objects.create(
			first_name="Archive",
			last_name="Player",
			position=Player.Position.OFFENCE,
			nll_team="Halifax Thunderbirds",
		)
		self.client.force_login(self.user)

	def test_regular_draft_is_archived_idempotently_and_visible_in_history(self):
		draft = Draft.objects.create(
			league=self.league,
			draft_type=Draft.DraftType.REDRAFT,
			completed=True,
			total_rounds=1,
		)
		DraftPick.objects.create(draft=draft, round=1, pick_number=1, overall_pick=1, team=self.team, player=self.player)

		archive_draft(draft, season_year=2026)
		archive_draft(draft, season_year=2026)

		self.assertEqual(DraftHistory.objects.count(), 1)
		archive = DraftHistory.objects.get()
		self.assertEqual(archive.draft_type, DraftHistory.DraftType.REDRAFT)
		self.assertEqual(archive.season_year, 2026)
		self.assertEqual(archive.results[0]["player_name"], "Archive Player")
		response = self.client.get(reverse("league_history", args=[self.league.id]))
		self.assertContains(response, "Re-Draft Draft")
		self.assertContains(response, reverse("league_history_draft", args=[self.league.id, archive.id]))
		response = self.client.get(reverse("league_history_draft", args=[self.league.id, archive.id]))
		self.assertContains(response, "Archive Player")

	def test_rookie_draft_is_archived_with_its_season(self):
		rookie_draft = RookieDraft.objects.create(
			league=self.league,
			season_year=2027,
			completed=True,
		)
		RookieDraftPick.objects.create(
			draft=rookie_draft,
			round=1,
			pick_number=1,
			overall_pick=1,
			team=self.team,
			player=self.player,
		)

		archive_rookie_draft(rookie_draft)

		archive = DraftHistory.objects.get()
		self.assertEqual(archive.draft_type, DraftHistory.DraftType.ROOKIE)
		self.assertEqual(archive.season_year, 2027)
		self.assertEqual(archive.total_rounds, 1)


class PlayersRookieTests(TestCase):
	def test_players_list_combines_goalies_and_runners_with_position_scoring(self):
		from bs4 import BeautifulSoup
		user = get_user_model().objects.create_user(username="combined-players")
		league = League.objects.create(name="Combined Players", commissioner=user, season=2027, scoring_goals=2, scoring_goalie_saves=1, scoring_goalie_goals_against=-1)
		week = Week.objects.create(season=2027, week_number=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 28))
		game = Game.objects.create(week=week, date=date(2026, 11, 27), home_team="Home", away_team="Away")
		runner = Player.objects.create(first_name="Runner", last_name="Example", position=Player.Position.OFFENCE)
		goalie = Player.objects.create(first_name="Goalie", last_name="Example", position=Player.Position.GOALIE)
		PlayerGameStat.objects.create(player=runner, game=game, goals=3)
		PlayerGameStat.objects.create(player=goalie, game=game, saves=20, goals_against=5)
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		response = self.client.get(reverse("players"), {"season": 2027})
		items = {item["player"].id: item for item in response.context["players"]}
		self.assertEqual(items[runner.id]["fantasy_points"], 6)
		self.assertEqual(items[goalie.id]["fantasy_points"], 15)
		soup = BeautifulSoup(response.content, "html.parser")
		headings = [heading.get("title") for heading in soup.find_all("th")]
		self.assertIn("Saves", headings)
		self.assertIn("Loose balls", headings)
		self.assertEqual(headings[headings.index("Goals"):headings.index("Goals against") + 1], ["Goals", "Assists", "Loose balls", "Caused turnovers", "Blocked shots", "Turnovers", "Saves", "Save percentage", "Wins", "Goals against"])
		rows = soup.select("table tbody tr")
		runner_cells = [cell.get_text(strip=True) for cell in next(row for row in rows if "Example, Runner" in row.get_text()).find_all("td")]
		goalie_cells = [cell.get_text(strip=True) for cell in next(row for row in rows if "Example, Goalie" in row.get_text()).find_all("td")]
		self.assertEqual(runner_cells[headings.index("Saves")], "-")
		self.assertEqual(goalie_cells[headings.index("Saves")], "20")
		self.assertEqual(goalie_cells[headings.index("Loose balls")], "-")
		response = self.client.get(reverse("players"), {"season": 2027, "position": "G"})
		self.assertEqual([item["player"] for item in response.context["players"]], [goalie])

	def test_rookie_filter_and_modal_use_selected_league_season(self):
		user = get_user_model().objects.create_user(username="rookie-season", password="test-password")
		old_league = League.objects.create(name="Old Season", commissioner=user, season=2025)
		league = League.objects.create(name="Current Season", commissioner=user, season=2026)
		current_rookie = Player.objects.create(first_name="Current", last_name="Rookie", position=Player.Position.OFFENCE, is_rookie=True, rookie_season=2026)
		former_rookie = Player.objects.create(first_name="Former", last_name="Rookie", position=Player.Position.OFFENCE, is_rookie=True, rookie_season=2025)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		self.client.force_login(user)

		response = self.client.get(reverse("players"), {"position": "R"})
		self.assertEqual([item["player"] for item in response.context["players"]], [current_rookie])
		self.assertContains(response, "rounded-full bg-pink-100")

		for player, expected in ((current_rookie, True), (former_rookie, False)):
			response = self.client.get(reverse("player_detail_modal", args=[player.id]))
			self.assertEqual(response.json()["player"]["is_current_rookie"], expected)

		response = self.client.get(reverse("player_detail_modal", args=[former_rookie.id]), {"league_id": old_league.id})
		self.assertTrue(response.json()["player"]["is_current_rookie"])

	def test_rookie_filter_without_a_season_excludes_unknown_rookies(self):
		Player.objects.create(first_name="Unknown", last_name="Rookie", position=Player.Position.OFFENCE, is_rookie=True)

		response = self.client.get(reverse("players"), {"position": "R"})
		self.assertEqual(response.context["players"], [])

	def test_rookie_status_without_a_league_uses_latest_available_season(self):
		user = get_user_model().objects.create_user(username="old-league-owner")
		League.objects.create(name="Old Season", commissioner=user, season=2025)
		Week.objects.create(season=2026, week_number=1, start_date=date(2025, 12, 1), end_date=date(2025, 12, 7))
		rookie = Player.objects.create(first_name="Current", last_name="Rookie", position=Player.Position.OFFENCE, is_rookie=True, rookie_season=2026)

		response = self.client.get(reverse("players"), {"position": "R"})
		self.assertEqual([item["player"] for item in response.context["players"]], [rookie])
		self.assertContains(response, "rounded-full bg-pink-100")
		response = self.client.get(reverse("player_detail_modal", args=[rookie.id]))
		self.assertTrue(response.json()["player"]["is_current_rookie"])


class DraftRoomTests(TestCase):
	def test_draft_preview_moves_transition_to_defence_for_offence(self):
		from types import SimpleNamespace
		from .views import build_draft_team_preview
		league = League(roster_format="bestball", roster_forwards=2, roster_defense=2)
		transition = Player(first_name="Transition", last_name="Player", position=Player.Position.TRANSITION)
		first = Player(first_name="First", last_name="Offence", position=Player.Position.OFFENCE)
		second = Player(first_name="Second", last_name="Offence", position=Player.Position.OFFENCE)
		preview = build_draft_team_preview(league, [SimpleNamespace(player=player) for player in (transition, first, second)])
		self.assertEqual([slot["player"] for slot in preview["offense_slots"]], [second, first])
		self.assertEqual(preview["defense_slots"][0]["player"], transition)
		self.assertEqual(preview["overflow_picks"], [])

	def test_draft_preview_warns_when_no_compatible_slot(self):
		from types import SimpleNamespace
		from .views import build_draft_team_preview
		league = League(roster_format="bestball", roster_forwards=1, roster_defense=1)
		first = Player(first_name="First", last_name="Offence", position=Player.Position.OFFENCE)
		second = Player(first_name="Second", last_name="Offence", position=Player.Position.OFFENCE)
		pick = SimpleNamespace(player=second)
		preview = build_draft_team_preview(league, [SimpleNamespace(player=first), pick])
		self.assertEqual(preview["overflow_picks"], [pick])
		self.assertIsNone(preview["defense_slots"][0]["player"])

	def test_draft_preview_uses_bench_before_warning(self):
		from types import SimpleNamespace
		from .views import build_draft_team_preview
		league = League(roster_format="traditional", roster_forwards=1, roster_defense=1, roster_bench=1)
		first = Player(first_name="First", last_name="Offence", position=Player.Position.OFFENCE)
		second = Player(first_name="Second", last_name="Offence", position=Player.Position.OFFENCE)
		preview = build_draft_team_preview(league, [SimpleNamespace(player=first), SimpleNamespace(player=second)])
		self.assertEqual(preview["bench_slots"][0]["player"], second)
		self.assertEqual(preview["overflow_picks"], [])

	def test_draft_room_displays_position_full_warning(self):
		user = get_user_model().objects.create_user(username="full-position-owner")
		league = League.objects.create(name="Full Position", commissioner=user, roster_format="bestball", roster_forwards=1, roster_defense=1)
		team = Team.objects.create(name="Full Team", league=league, season_year=league.season)
		FantasyTeamOwner.objects.create(user=user, team=team)
		draft = Draft.objects.create(league=league, total_rounds=2)
		for number in (1, 2):
			player = Player.objects.create(first_name=f"Forward{number}", last_name="Player", position=Player.Position.OFFENCE)
			DraftPick.objects.create(draft=draft, round=number, pick_number=1, overall_pick=number, team=team, player=player)
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		response = self.client.get(reverse("draft_room"))
		self.assertContains(response, "Position is full, I suggest selecting a different position.")
		self.assertContains(response, "Forward2 Player")
		self.assertNotContains(response, "Additional picks:")

	def test_favorites_are_private_and_filter_available_players(self):
		user = get_user_model().objects.create_user(username="favorite-owner")
		other = get_user_model().objects.create_user(username="favorite-other")
		league = League.objects.create(name="Favorite League", commissioner=user, season=2027, league_type="redraft")
		team = Team.objects.create(name="Favorite Team", league=league, season_year=2027)
		other_team = Team.objects.create(name="Other Team", league=league, season_year=2027)
		FantasyTeamOwner.objects.create(user=user, team=team)
		FantasyTeamOwner.objects.create(user=other, team=other_team)
		draft = Draft.objects.create(league=league, total_rounds=1)
		favorite = Player.objects.create(first_name="Favorite", last_name="Player", position=Player.Position.GOALIE)
		other_player = Player.objects.create(first_name="Other", last_name="Player", position=Player.Position.OFFENCE)
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		url = reverse("draft_favorite", args=["regular", draft.id, favorite.id])
		self.assertEqual(self.client.post(url, {"favorite": "1"}).json(), {"favorite": True})
		self.assertEqual(self.client.post(url, {"favorite": "1"}).status_code, 200)
		self.assertEqual(DraftFavorite.objects.count(), 1)
		response = self.client.get(reverse("draft_room"), {"favorites": "1", "position": "G"})
		self.assertEqual(list(response.context["available_players"]), [favorite])
		self.assertContains(response, 'aria-pressed="true"')
		response = self.client.get(reverse("draft_room"), {"favorites": "1", "search": "Other"})
		self.assertEqual(list(response.context["available_players"]), [])
		self.client.force_login(other)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		response = self.client.get(reverse("draft_room"), {"favorites": "1"})
		self.assertEqual(list(response.context["available_players"]), [])
		outsider = get_user_model().objects.create_user(username="favorite-outsider")
		self.client.force_login(outsider)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		self.assertEqual(self.client.post(url, {"favorite": "1"}).status_code, 403)
		self.assertFalse(DraftFavorite.objects.filter(user=outsider).exists())
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		self.assertEqual(self.client.post(url, {"favorite": "0"}).json(), {"favorite": False})
		self.assertFalse(DraftFavorite.objects.filter(user=user).exists())
		self.assertFalse(DraftFavorite.objects.filter(player=other_player).exists())

	def test_rookie_and_regular_favorites_are_separate(self):
		user = get_user_model().objects.create_user(username="rookie-favorite-owner")
		league = League.objects.create(name="Rookie Favorite League", commissioner=user, season=2027, league_type="dynasty", startup_draft_completed=True)
		team = Team.objects.create(name="Rookie Favorite Team", league=league, season_year=2027)
		FantasyTeamOwner.objects.create(user=user, team=team)
		regular = Draft.objects.create(league=league)
		rookie = RookieDraft.objects.create(league=league, season_year=2027)
		player = Player.objects.create(first_name="Rookie", last_name="Favorite", position=Player.Position.OFFENCE, is_rookie=True, rookie_season=2027)
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		url = reverse("draft_favorite", args=["rookie", rookie.id, player.id])
		self.assertEqual(self.client.post(url, {"favorite": "1"}).status_code, 200)
		veteran = Player.objects.create(first_name="Veteran", last_name="Player", position=Player.Position.OFFENCE)
		self.assertEqual(self.client.post(reverse("draft_favorite", args=["rookie", rookie.id, veteran.id]), {"favorite": "1"}).status_code, 400)
		self.assertFalse(regular.favorites.exists())
		response = self.client.get(reverse("draft_room"), {"favorites": "1"})
		self.assertEqual(list(response.context["available_players"]), [player])
		self.assertContains(response, 'id="favorites-filter"')
		rookie.completed = True
		rookie.save(update_fields=["completed"])
		self.assertEqual(self.client.post(url, {"favorite": "1"}).status_code, 400)

	def test_retired_player_is_excluded_and_cannot_be_drafted(self):
		user = get_user_model().objects.create_user(username="retired-draft-user")
		league = League.objects.create(name="Retired Draft", commissioner=user, season=2027, league_type="redraft")
		team = Team.objects.create(name="Draft Team", league=league, season_year=2027)
		FantasyTeamOwner.objects.create(user=user, team=team)
		draft = Draft.objects.create(league=league, is_active=True, total_rounds=1)
		DraftPosition.objects.create(draft=draft, team=team, position=1)
		pick = DraftPick.objects.create(draft=draft, round=1, pick_number=1, overall_pick=1, team=team)
		retired = Player.objects.create(first_name="Matt", last_name="Vinc", position=Player.Position.GOALIE)
		active = Player.objects.create(first_name="Active", last_name="Player", position=Player.Position.OFFENCE)
		NLLTransaction.objects.create(player=retired, player_name="Matt Vinc", transaction_type="retired", transaction_date=date(2026, 11, 28))
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		response = self.client.get(reverse("draft_room"))
		self.assertIn(active, response.context["available_players"])
		self.assertNotIn(retired, response.context["available_players"])
		self.client.post(reverse("make_draft_pick", args=[draft.id]), {"player_id": retired.id})
		pick.refresh_from_db()
		self.assertIsNone(pick.player)

	def test_completed_redraft_roster_uses_league_season(self):
		user = get_user_model().objects.create_user(username="season-drafter", password="test-password")
		league = League.objects.create(name="2027 Redraft", commissioner=user, season=2027, league_type="redraft", roster_format="bestball", draft_locked=True)
		team = Team.objects.create(name="2027 Team", league=league, season_year=2027)
		FantasyTeamOwner.objects.create(user=user, team=team)
		draft = Draft.objects.create(league=league, is_active=True, total_rounds=1)
		DraftPosition.objects.create(draft=draft, team=team, position=1)
		DraftPick.objects.create(draft=draft, round=1, pick_number=1, overall_pick=1, team=team)
		player = Player.objects.create(first_name="Drafted", last_name="Player", position=Player.Position.OFFENCE)
		DraftFavorite.objects.create(user=user, player=player, draft=draft)
		self.client.force_login(user)

		self.client.post(reverse("make_draft_pick", args=[draft.id]), {"player_id": player.id})
		draft.refresh_from_db()
		league.refresh_from_db()
		self.assertTrue(draft.completed)
		self.assertFalse(draft.favorites.exists())
		self.assertFalse(league.draft_locked)
		self.assertTrue(Roster.objects.filter(team=team, player=player, season=2027).exists())
		response = self.client.get(reverse("team_detail", args=[team.id]))
		self.assertContains(response, "Player, Drafted")

	def test_draft_room_filters_available_players_by_position_and_search(self):
		user = get_user_model().objects.create_user(username="position-filter", password="test-password")
		league = League.objects.create(name="Position Filter League", commissioner=user)
		Team.objects.create(name="Filter Team", league=league, season_year=league.season)
		Draft.objects.create(league=league, total_rounds=1)
		offense = Player.objects.create(first_name="Offense", last_name="Player", position=Player.Position.OFFENCE)
		goalie = Player.objects.create(first_name="Goalie", last_name="Player", position=Player.Position.GOALIE)
		transition = Player.objects.create(
			first_name="Searchable",
			last_name="Transition",
			position=Player.Position.TRANSITION,
		)
		rookie = Player.objects.create(
			first_name="Current",
			last_name="Rookie",
			position=Player.Position.DEFENCE,
			is_rookie=True,
			rookie_season=league.season,
		)
		former_rookie = Player.objects.create(
			first_name="Former",
			last_name="Rookie",
			position=Player.Position.DEFENCE,
			is_rookie=True,
			rookie_season=league.season - 1,
		)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		self.client.force_login(user)

		response = self.client.get(reverse("draft_room"))
		self.assertEqual(set(response.context["available_players"]), {offense, goalie, transition, rookie, former_rookie})
		self.assertContains(response, 'data-position-filter="O" aria-pressed="false"')

		response = self.client.get(reverse("draft_room"), {"position": "G"})
		self.assertEqual(list(response.context["available_players"]), [goalie])

		response = self.client.get(reverse("draft_room"), {"position": ["O", "T"], "search": "searchable"})
		self.assertEqual(list(response.context["available_players"]), [transition])
		self.assertNotIn(offense, response.context["available_players"])

		response = self.client.get(reverse("draft_room"), {"position": "R"})
		self.assertEqual(list(response.context["available_players"]), [rookie])
		self.assertContains(response, 'data-position-filter="R" aria-pressed="true"')
		self.assertContains(response, "bg-pink-100")
		self.assertContains(response, 'rounded-full bg-pink-100')

		response = self.client.get(reverse("draft_room"), {"position": ["G", "R"]})
		self.assertEqual(set(response.context["available_players"]), {goalie, rookie})
		self.assertContains(response, "data-position-filter=\"O\"")
		self.assertContains(response, "Search players")
		self.assertContains(response, 'name="position" value="R"')

	def test_draft_status_reflects_new_active_draft_picks(self):
		user = get_user_model().objects.create_user(username="draft-status", password="test-password")
		league = League.objects.create(name="Draft Status League", commissioner=user)
		team = Team.objects.create(name="Status Team", league=league, season_year=league.season)
		draft = Draft.objects.create(league=league, is_active=True, total_rounds=1)
		player = Player.objects.create(first_name="Status", last_name="Player", position=Player.Position.OFFENCE)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		self.client.force_login(user)

		response = self.client.get(reverse("draft_status"))
		self.assertEqual(response.json()["draft"]["selected_pick_count"], 0)

		DraftPick.objects.create(draft=draft, round=1, pick_number=1, overall_pick=1, team=team, player=player)
		draft.current_pick = 2
		draft.save(update_fields=["current_pick"])
		response = self.client.get(reverse("draft_status"))
		self.assertEqual(response.json()["draft"]["selected_pick_count"], 1)
		self.assertEqual(response.json()["draft"]["current_pick"], 2)

	def test_player_modal_marks_only_current_season_rookies(self):
		user = get_user_model().objects.create_user(username="modal-rookie", password="test-password")
		league = League.objects.create(name="Modal Rookie League", commissioner=user)
		former_rookie = Player.objects.create(
			first_name="Former",
			last_name="Rookie",
			position=Player.Position.OFFENCE,
			is_rookie=True,
			rookie_season=league.season - 1,
		)

		response = self.client.get(reverse("player_detail_modal", args=[former_rookie.id]), {"league_id": league.id})
		self.assertFalse(response.json()["player"]["is_current_rookie"])

	def test_draft_room_shows_players_in_league_roster_slots(self):
		user = get_user_model().objects.create_user(username="slot-drafter", password="test-password")
		league = League.objects.create(
			name="Slot Preview League",
			commissioner=user,
			roster_format="traditional",
			roster_forwards=2,
			roster_defense=2,
			roster_bench=1,
			roster_size=5,
		)
		team = Team.objects.create(name="Slot Team", league=league, season_year=league.season)
		FantasyTeamOwner.objects.create(user=user, team=team)
		draft = Draft.objects.create(league=league, total_rounds=5, is_active=True)
		offense = Player.objects.create(first_name="Offense", last_name="One", position=Player.Position.OFFENCE)
		defense = Player.objects.create(first_name="Defense", last_name="One", position=Player.Position.DEFENCE)
		transition = Player.objects.create(first_name="Transition", last_name="One", position=Player.Position.TRANSITION)
		DraftPick.objects.create(draft=draft, round=1, pick_number=1, overall_pick=1, team=team, player=offense)
		DraftPick.objects.create(draft=draft, round=1, pick_number=2, overall_pick=2, team=team, player=defense)
		DraftPick.objects.create(draft=draft, round=1, pick_number=3, overall_pick=3, team=team, player=transition)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		self.client.force_login(user)

		response = self.client.get(reverse("draft_room"))
		preview = response.context["team_preview"]
		self.assertEqual(preview["offense_slots"][0]["player"], offense)
		self.assertEqual(preview["defense_slots"][0]["player"], defense)
		self.assertEqual(preview["offense_slots"][1]["player"], transition)
		self.assertEqual(len(preview["bench_slots"]), 1)
		self.assertContains(response, "Your Team Preview")
		self.assertContains(response, "3/3 drafted")
		self.assertEqual(response.context["draft_selected_pick_count"], 3)
		self.assertContains(response, "refreshDraftRoomWhenChanged")
		self.assertContains(response, f"openPlayerDetails({offense.id})")
		self.assertContains(response, "switchPlayerDetailsTab('transactions')")
		self.assertContains(response, "switchPlayerDetailsTab('stats')")

	def test_draft_enforces_turn_order_and_shows_personal_board(self):
		first_user = get_user_model().objects.create_user(username="first-drafter", password="test-password")
		second_user = get_user_model().objects.create_user(username="second-drafter", password="test-password")
		league = League.objects.create(name="Ordered Draft League", commissioner=first_user)
		first_team = Team.objects.create(name="First Team", league=league, season_year=league.season)
		second_team = Team.objects.create(name="Second Team", league=league, season_year=league.season)
		FantasyTeamOwner.objects.create(user=first_user, team=first_team)
		FantasyTeamOwner.objects.create(user=second_user, team=second_team)
		draft = Draft.objects.create(league=league, is_active=True, total_rounds=2)
		DraftPosition.objects.create(draft=draft, team=first_team, position=1)
		DraftPosition.objects.create(draft=draft, team=second_team, position=2)
		first_pick = DraftPick.objects.create(draft=draft, round=1, pick_number=1, overall_pick=1, team=first_team)
		second_pick = DraftPick.objects.create(draft=draft, round=1, pick_number=2, overall_pick=2, team=second_team)
		DraftPick.objects.create(draft=draft, round=2, pick_number=1, overall_pick=3, team=second_team)
		future_first_pick = DraftPick.objects.create(draft=draft, round=2, pick_number=2, overall_pick=4, team=first_team)
		first_player = Player.objects.create(first_name="First", last_name="Target", position=Player.Position.OFFENCE)
		second_player = Player.objects.create(first_name="Second", last_name="Target", position=Player.Position.DEFENCE)

		self.client.force_login(second_user)
		response = self.client.post(reverse("make_draft_pick", args=[draft.id]), {"player_id": second_player.id})

		self.assertRedirects(response, reverse("draft_room"), fetch_redirect_response=False)
		self.assertIsNone(DraftPick.objects.get(id=second_pick.id).player)

		self.client.force_login(first_user)
		self.client.post(reverse("make_draft_pick", args=[draft.id]), {"player_id": first_player.id})
		draft.refresh_from_db()
		self.assertEqual(draft.current_pick, 2)
		self.assertTrue(ChatMessage.objects.filter(
			league=league,
			message="[Draft] First Team selected First Target (Round 1)",
		).exists())

		self.client.force_login(second_user)
		response = self.client.post(reverse("make_draft_pick", args=[draft.id]), {"player_id": second_player.id})

		self.assertRedirects(response, reverse("draft_room"), fetch_redirect_response=False)
		self.assertEqual(DraftPick.objects.get(id=first_pick.id).player, first_player)
		self.assertEqual(DraftPick.objects.get(id=second_pick.id).player, second_player)

		self.client.force_login(first_user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()
		response = self.client.get(reverse("draft_room"))

		self.assertContains(response, "Your Team Preview")
		self.assertContains(response, "1/2 drafted")
		self.assertContains(response, "Ordered Draft League")
		self.assertEqual(
			list(response.context["user_picks"].values_list("id", flat=True)),
			[first_pick.id, future_first_pick.id],
		)

	def test_draft_pick_uses_the_team_on_the_clock_after_rollover(self):
		user = get_user_model().objects.create_user(username="rollover-drafter", password="test-password")
		league = League.objects.create(name="Rollover Draft League", commissioner=user)
		legacy_team = Team.objects.create(name="Legacy Team", league=league, season_year=league.season - 1)
		current_team = Team.objects.create(name="Current Team", league=league, season_year=league.season)
		FantasyTeamOwner.objects.create(user=user, team=legacy_team)
		FantasyTeamOwner.objects.create(user=user, team=current_team)
		draft = Draft.objects.create(league=league, is_active=True, total_rounds=1)
		DraftPosition.objects.create(draft=draft, team=current_team, position=1)
		DraftPick.objects.create(draft=draft, round=1, pick_number=1, overall_pick=1, team=current_team)
		player = Player.objects.create(first_name="Draft", last_name="Target", position=Player.Position.OFFENCE)
		self.client.force_login(user)

		response = self.client.post(reverse("make_draft_pick", args=[draft.id]), {"player_id": player.id})

		self.assertRedirects(response, reverse("draft_room"), fetch_redirect_response=False)
		self.assertEqual(DraftPick.objects.get(draft=draft).player, player)

	def test_rookie_draft_room_does_not_read_regular_draft_type(self):
		user = get_user_model().objects.create_user(username="rookie-draft-user", password="test-password")
		league = League.objects.create(
			name="Rookie Draft League",
			commissioner=user,
			league_type="dynasty",
			startup_draft_completed=True,
		)
		team = Team.objects.create(name="Rookie Draft Team", league=league, season_year=league.season)
		FantasyTeamOwner.objects.create(user=user, team=team)
		RookieDraft.objects.create(league=league, season_year=league.season)
		retired = Player.objects.create(first_name="Retired", last_name="Rookie", position=Player.Position.OFFENCE, is_rookie=True, rookie_season=league.season)
		eligible = Player.objects.create(first_name="Eligible", last_name="Rookie", position=Player.Position.OFFENCE, is_rookie=True, rookie_season=league.season)
		NLLTransaction.objects.create(player=retired, player_name="Retired Rookie", transaction_type="retired", transaction_date=date(2025, 11, 28))
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()

		response = self.client.get(reverse("draft_room"))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Rookie Draft Room")
		self.assertIn(eligible, response.context["available_players"])
		self.assertNotIn(retired, response.context["available_players"])


class FutureRookiePickTests(TestCase):
	def test_future_picks_exclude_legacy_teams(self):
		user = get_user_model().objects.create_user(username="future-pick-user", password="test-password")
		league = League.objects.create(
			name="Future Pick League",
			commissioner=user,
			league_type="dynasty",
			season=2027,
			startup_draft_completed=True,
		)
		Team.objects.create(name="Legacy Team", league=league)
		current_team = Team.objects.create(name="Current Team", league=league, season_year=2027)

		success, _, _ = create_future_rookie_picks(league.id, years_ahead=1, num_rounds=1)

		self.assertTrue(success)
		self.assertEqual(FutureRookiePick.objects.filter(league=league).count(), 1)
		self.assertEqual(FutureRookiePick.objects.get(league=league).team, current_team)


class ChatViewTests(TestCase):
	def test_chat_view_prefetches_sender_fantasy_teams(self):
		user = get_user_model().objects.create_user(username="chat-user", password="test-password")
		league = League.objects.create(name="Chat League", commissioner=user)
		team = Team.objects.create(name="Chat Team", league=league, season_year=league.season)
		FantasyTeamOwner.objects.create(user=user, team=team)
		ChatMessage.objects.create(league=league, sender=user, message="Chat prefetch works")
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()

		response = self.client.get(reverse("chat"))

		self.assertContains(response, "Chat prefetch works")
		self.assertContains(response, "Chat Team")

	def test_chat_view_resolves_a_prior_season_team_id(self):
		user = get_user_model().objects.create_user(username="season-chat-user", password="test-password")
		league = League.objects.create(name="Season Chat League", commissioner=user, season=2027)
		user_team = Team.objects.create(name="Current User Team", league=league, season_year=2027)
		previous_team = Team.objects.create(name="Other Team", league=league, season_year=2026)
		current_team = Team.objects.create(name="Other Team", league=league, season_year=2027)
		FantasyTeamOwner.objects.create(user=user, team=user_team)
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()

		response = self.client.get(reverse("chat"), {
			"chat_type": "team",
			"team_chat_id": previous_team.id,
		})

		self.assertContains(response, current_team.name)

	def test_legacy_team_chat_can_be_opened_and_sent(self):
		user = get_user_model().objects.create_user(username="legacy-chat-user", password="test-password")
		other_user = get_user_model().objects.create_user(username="legacy-chat-other", password="test-password")
		league = League.objects.create(name="Legacy Chat League", commissioner=user, season=2027)
		user_team = Team.objects.create(name="Legacy User Team", league=league)
		other_team = Team.objects.create(name="Legacy Other Team", league=league)
		FantasyTeamOwner.objects.create(user=user, team=user_team)
		FantasyTeamOwner.objects.create(user=other_user, team=other_team)
		self.client.force_login(user)
		session = self.client.session
		session["selected_league_id"] = league.id
		session.save()

		response = self.client.get(reverse("chat"), {
			"chat_type": "team",
			"team_chat_id": other_team.id,
		})
		self.assertContains(response, other_team.name)

		response = self.client.post(reverse("chat_post"), {
			"chat_type": "team",
			"team_chat_id": other_team.id,
			"message": "Legacy private chat works",
		})
		self.assertTrue(response.json()["success"])


class LeagueAutoSelectionTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_user(username="matchups-user", password="test-password")
		self.league = League.objects.create(name="Auto Select League", commissioner=self.user)
		team = Team.objects.create(name="Auto Select Team", league=self.league, season_year=self.league.season)
		FantasyTeamOwner.objects.create(user=self.user, team=team)
		self.client.force_login(self.user)

	def test_matchups_auto_selects_the_users_league(self):
		response = self.client.get(reverse("matchups"))

		self.assertEqual(response.status_code, 200)
		self.assertEqual(self.client.session["selected_league_id"], self.league.id)

	def test_team_page_shows_team_avatar_and_owner(self):
		team = Team.objects.get(name="Auto Select Team")
		response = self.client.get(reverse("team_detail", args=[team.id]))
		self.assertContains(response, "User: matchups-user")
		self.assertContains(response, 'title="Auto Select Team"')
		unowned = Team.objects.create(name="Unowned Team", league=self.league, season_year=self.league.season)
		response = self.client.get(reverse("team_detail", args=[unowned.id]))
		self.assertContains(response, 'title="Unowned Team"')
		self.assertNotContains(response, "User: matchups-user")

	def test_matchups_pin_viewer_team_without_changing_schedule(self):
		team = Team.objects.get(name="Auto Select Team")
		other_teams = [Team.objects.create(name=f"Opponent {number}", league=self.league, season_year=self.league.season) for number in range(3)]
		week = Week.objects.create(season=self.league.season, week_number=1, start_date=date(self.league.season - 1, 11, 27), end_date=date(self.league.season - 1, 11, 29))
		game = Game.objects.create(week=week, date=week.start_date, home_team="Home", away_team="Away")
		player = Player.objects.create(first_name="First", last_name="Scorer", position=Player.Position.OFFENCE)
		Roster.objects.create(league=self.league, team=team, player=player, season=self.league.season, week_added=1)
		PlayerGameStat.objects.create(player=player, game=game, goals=3)
		other_user = get_user_model().objects.create_user(username="opponent-viewer")
		FantasyTeamOwner.objects.create(user=other_user, team=other_teams[2])
		schedule = [[(other_teams[0].id, other_teams[1].id), (other_teams[2].id, team.id)]]
		with patch("web.views.get_cached_schedule", return_value=schedule):
			response = self.client.get(reverse("matchups"), {"week": 1})
			self.client.force_login(other_user)
			other_response = self.client.get(reverse("matchups"), {"week": 1})
		games = response.context["selected_week"]["games"]
		self.assertEqual(games[0]["home"], team)
		self.assertEqual(games[0]["away"], other_teams[2])
		self.assertEqual(games[1]["home"], other_teams[0])
		self.assertEqual(schedule[0][1], (other_teams[2].id, team.id))
		other_game = other_response.context["selected_week"]["games"][0]
		self.assertEqual(other_game["home"], other_teams[2])
		self.assertEqual(other_game["away"], team)
		self.assertGreater(games[0]["home_total"], games[0]["away_total"])
		self.assertEqual(games[0]["home_total"], other_game["away_total"])
		self.assertEqual(games[0]["home_result"], other_game["away_result"])
		self.assertEqual(games[0]["home_roster"], other_game["away_roster"])

	def test_matchups_pin_owned_team_when_another_has_a_bye(self):
		team = Team.objects.get(name="Auto Select Team")
		second_team = Team.objects.create(name="Second Owned Team", league=self.league, season_year=self.league.season)
		FantasyTeamOwner.objects.create(user=self.user, team=second_team)
		opponents = [Team.objects.create(name=f"Bye Opponent {number}", league=self.league, season_year=self.league.season) for number in range(3)]
		schedule = [[(opponents[0].id, opponents[1].id), (opponents[2].id, second_team.id)]]
		with patch("web.views.get_cached_schedule", return_value=schedule):
			response = self.client.get(reverse("matchups"), {"week": 1})
		games = response.context["selected_week"]["games"]
		self.assertEqual(games[0]["home"], second_team)
		self.assertNotEqual(games[0]["home"], team)

	def test_matchups_start_collapsed_and_show_goalies_under_defence(self):
		from bs4 import BeautifulSoup
		team = Team.objects.get(name="Auto Select Team")
		Team.objects.create(name="Opponent Team", league=self.league, season_year=self.league.season)
		Week.objects.create(season=self.league.season, week_number=1, start_date=date(self.league.season - 1, 11, 27), end_date=date(self.league.season - 1, 11, 29))
		goalie = Player.objects.create(first_name="Goalie", last_name="Example", position=Player.Position.GOALIE)
		Roster.objects.create(league=self.league, team=team, player=goalie, season=self.league.season, week_added=1)
		for number in range(7):
			player = Player.objects.create(first_name=f"Forward{number}", last_name="Example", position=Player.Position.OFFENCE)
			Roster.objects.create(league=self.league, team=team, player=player, season=self.league.season, week_added=1)

		response = self.client.get(reverse("matchups"), {"week": 1})
		self.assertEqual(response.status_code, 200)
		soup = BeautifulSoup(response.content, "html.parser")
		matchup = soup.select_one("details.group")
		self.assertIsNotNone(matchup)
		self.assertFalse(matchup.has_attr("open"))
		self.assertIn("Auto Select Team", matchup.summary.get_text())
		self.assertIn("Opponent Team", matchup.summary.get_text())
		self.assertNotIn("Goalie", [heading.get_text(strip=True) for heading in matchup.find_all("h5")])
		defence = next(heading.parent for heading in matchup.find_all("h5") if heading.get_text(strip=True) == "Defence" and "Example, Goalie" in heading.parent.get_text())
		self.assertIn("Example, Goalie", defence.get_text())
		for number in range(7):
			self.assertIn(f"Example, Forward{number}", matchup.get_text())

	def test_standings_auto_selects_the_users_league(self):
		response = self.client.get(reverse("standings"))

		self.assertEqual(response.status_code, 200)
		self.assertEqual(self.client.session["selected_league_id"], self.league.id)


class LeagueTeamCountTests(TestCase):
	def test_my_leagues_counts_only_the_current_season_teams(self):
		user = get_user_model().objects.create_user(username="league-count-user", password="test-password")
		league = League.objects.create(name="Rollover League", commissioner=user, max_teams=6, season=2027)
		for season_year in (2026, 2027):
			for number in range(1, 7):
				Team.objects.create(name=f"Team {number}", league=league, season_year=season_year)
		self.client.force_login(user)

		response = self.client.get(reverse("league_list"))

		self.assertEqual(league.active_team_count, 6)
		self.assertContains(response, "6/6 teams")
		self.assertNotContains(response, "12/6 teams")


class LeagueJoinTests(TestCase):
	def test_joining_after_a_rollover_uses_current_season_capacity(self):
		commissioner = get_user_model().objects.create_user(username="join-commissioner", password="test-password")
		user = get_user_model().objects.create_user(username="joining-user", password="test-password")
		league = League.objects.create(name="Open Rollover League", commissioner=commissioner, max_teams=6, season=2027)
		for number in range(1, 7):
			Team.objects.create(name=f"Previous Team {number}", league=league, season_year=2026)
		self.client.force_login(user)

		response = self.client.get(reverse("team_create", args=[league.id]))

		self.assertContains(response, "Current Teams:</strong> 0/6")

		response = self.client.post(reverse("team_create", args=[league.id]), {"name": "New Season Team"})

		self.assertRedirects(response, reverse("league_detail", args=[league.id]))
		self.assertTrue(FantasyTeamOwner.objects.filter(user=user, team__name="New Season Team").exists())
		self.assertTrue(Team.objects.filter(name="New Season Team", league=league, season_year=2027).exists())
		self.assertEqual(self.client.session["selected_league_id"], league.id)


class LeaveLeagueTests(TestCase):
	def setUp(self):
		self.commissioner = get_user_model().objects.create_user(username="leave-commissioner", password="test-password")
		self.user = get_user_model().objects.create_user(username="leaving-user", password="test-password")
		self.league = League.objects.create(name="Leave League", commissioner=self.commissioner)
		self.team = Team.objects.create(name="Leaving Team", league=self.league, season_year=self.league.season)
		FantasyTeamOwner.objects.create(user=self.user, team=self.team)
		self.client.force_login(self.user)

	def test_member_can_leave_and_returns_to_home(self):
		session = self.client.session
		session["selected_league_id"] = self.league.id
		session.save()

		response = self.client.post(reverse("leave_league", args=[self.league.id]))

		self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
		self.assertFalse(Team.objects.filter(id=self.team.id).exists())
		self.assertNotIn("selected_league_id", self.client.session)

	def test_commissioner_cannot_leave(self):
		commissioner_team = Team.objects.create(
			name="Commissioner Team", league=self.league, season_year=self.league.season,
		)
		FantasyTeamOwner.objects.create(user=self.commissioner, team=commissioner_team)
		self.client.force_login(self.commissioner)

		response = self.client.post(reverse("leave_league", args=[self.league.id]))

		self.assertRedirects(response, reverse("league_settings_section", args=[self.league.id, "operations"]))
		self.assertTrue(Team.objects.filter(id=commissioner_team.id).exists())
