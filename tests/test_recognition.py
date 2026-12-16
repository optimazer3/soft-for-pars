import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from app import recognition as rec


def row(day, state="queued", role="Врач"):
    return dict(assignment_local_date=f"2026-12-{day:02}", employee_role=role,
                audio_uploaded=state != "no_audio", analysis_state=state, return_date="returned")


class RecognitionTests(unittest.IsolatedAsyncioTestCase):
    def test_cutoff_and_distinct_dates(self):
        rows = [row(7), row(8), row(9, "analyzed"), row(9), row(10), row(11, "no_audio"),
                row(12, "no_dialogs"), row(13), row(13), row(14),
                row(7, "analyzed", "Консультант"), row(8, "no_audio", "Консультант"),
                row(8, role="CONSULTANT")]
        result = rec.summarize(rows, date(2026, 12, 7), date(2026, 12, 13))
        self.assertEqual(result["doctors"], {"dates": ["2026-12-10", "2026-12-13"], "span": 4})
        self.assertEqual(result["consultants"], {"dates": ["2026-12-08"], "span": 6})

    def test_history_only(self):
        for state in ("analyzed", "low_speech", "all_filtered", "stt_error", "not_processed"):
            with self.subTest(state=state):
                rows = [row(8), dict(row(8, None), processed=True), row(9), row(10, state),
                        dict(row(11), return_date=None), dict(row(12), audio_uploaded=False),
                        dict(row(13, None), processed=False)]
                result = rec.summarize(rows, date(2026, 12, 7), date(2026, 12, 13))
                dates = ["2026-12-13"] if state == "analyzed" else ["2026-12-09", "2026-12-13"]
                self.assertEqual(result["doctors"]["dates"], dates)
                self.assertEqual(result["consultants"]["dates"], [])

    @patch.object(rec.db, "execute")
    @patch.object(rec.db, "query")
    @patch.object(rec.collector, "report_client", new_callable=AsyncMock)
    async def test_report_with_old_cutoff_is_recalculated(self, login, query, execute):
        sunday = datetime(2026, 12, 13, 11, tzinfo=rec.SAMARA)
        monday = sunday + timedelta(days=1)
        host = rec.PROJECTS[0][0]
        old = {"week_start": "2026-12-07", "doctors": {"dates": [], "span": 0}}
        query.return_value = [dict(id=1, base_url="https://" + host, enabled=True,
                                   slot=monday.date(), host=host, checked_at=monday, result=old)]
        login.return_value.host = host
        login.return_value._get_json.return_value = {
            "assignments": [row(7, "analyzed"), row(8), row(8, "no_audio")],
        }
        self.assertEqual(next(rec.projects(monday, sunday, True))["status"], "pending")
        await rec.collect(monday)
        refreshed = execute.call_args.args[1][4].obj
        self.assertEqual(refreshed["version"], rec.REPORT_VERSION)
        self.assertEqual(refreshed["doctors"], {"dates": ["2026-12-08"], "span": 6})

    @patch.object(rec.db, "query")
    def test_schedule(self, query):
        query.return_value = [dict(id=i, base_url="https://" + host, enabled=True, slot=None)
                              for i, (host, _, _) in enumerate(reversed(rec.PROJECTS))]
        sunday = datetime(2026, 12, 13, 7, tzinfo=timezone.utc)
        self.assertEqual(rec.latest_sunday_slot(sunday - timedelta(seconds=1)).day, 6)
        self.assertEqual([p["status"] for p in rec.projects(sunday, sunday, True)],
                         ["pending", "waiting", "waiting", "pending", "waiting", "waiting"])
        monday = sunday + timedelta(days=1)
        projects = list(rec.projects(monday, sunday, True))
        self.assertEqual([p["id"] for p in projects], [5, 4, 3, 2, 1, 0])
        self.assertEqual([p["slot"] for p in projects], [monday] * 6)

    @patch.object(rec.db, "get_settings", return_value={"schedule_enabled": True})
    @patch.object(rec.db, "execute")
    @patch.object(rec.db, "query")
    @patch.object(rec.collector, "report_client", new_callable=AsyncMock)
    async def test_wednesday_refreshes_only_imoptika_and_nadin(self, login, query, execute, _settings):
        hosts = [host for host, _, _ in rec.PROJECTS]
        saved = {}

        def read_reports(_sql, slots):
            rows = []
            for client_id, host in enumerate(hosts):
                client = dict(id=client_id, base_url="https://" + host, enabled=True)
                reports = [saved[client_id, slot] for slot in slots if (client_id, slot) in saved]
                rows.extend([{**client, **report} for report in reports] or [dict(client, slot=None)])
            return rows

        def save_report(_sql, params):
            client_id, slot, host, checked_at, result = params[:5]
            saved[client_id, slot] = dict(slot=slot, host=host, checked_at=checked_at, result=result.obj)

        async def open_project(client_id):
            client = AsyncMock(host=hosts[client_id])
            client._get_json.return_value = {"assignments": [row(13), row(14), row(15), row(16)]}
            return client

        query.side_effect = read_reports
        execute.side_effect = save_report
        login.side_effect = open_project

        monday = datetime(2026, 12, 14, 11, tzinfo=rec.SAMARA)
        wednesday = monday + timedelta(days=2)
        await rec.collect(monday)
        self.assertEqual({key[0] for key in saved if key[1] == monday.date()}, set(range(6)))
        self.assertEqual(rec.report(wednesday - timedelta(seconds=1))["week_start"], date(2026, 12, 7))
        await rec.collect(wednesday - timedelta(seconds=1))
        self.assertEqual(execute.call_count, 6)

        await rec.collect(wednesday)
        expected = {0, 3}  # Имидж and Надин
        self.assertEqual({key[0] for key in saved if key[1] == wednesday.date()}, expected)
        report = rec.report(wednesday)
        self.assertEqual(report["week_start"], monday.date())
        for item in report["projects"]:
            if item["id"] in expected:
                self.assertEqual(item["status"], "ready")
                self.assertEqual(item["result"]["doctors"]["dates"], ["2026-12-14", "2026-12-15"])
                self.assertTrue(item["preliminary"])
            else:
                self.assertEqual(item["status"], "waiting")
        await rec.collect(wednesday + timedelta(hours=1))
        self.assertEqual(execute.call_count, 8)

        sunday = monday + timedelta(days=6)
        await rec.collect(sunday)
        self.assertEqual(saved[0, sunday.date()]["result"]["through"], "2026-12-19")
        next_monday = monday + timedelta(days=7)
        await rec.collect(next_monday)
        self.assertEqual({key[0] for key in saved if key[1] == next_monday.date()}, set(range(6)))

    @patch.object(rec.db, "execute")
    @patch.object(rec.db, "query")
    @patch.object(rec.collector, "report_client", new_callable=AsyncMock)
    async def test_only_due_and_no_repeat(self, login, query, execute):
        sunday = datetime(2026, 12, 13, 11, tzinfo=rec.SAMARA)
        host = rec.PROJECTS[0][0]
        login.return_value.host = host
        login.return_value._get_json.return_value = {"assignments": [row(6), row(11), row(13), row(14)]}
        client = dict(id=1, base_url="https://" + host, enabled=True, slot=None)
        query.return_value = [client, dict(client, id=2, base_url="https://odv.optmzr.ru")]
        await rec.collect(sunday)
        execute.assert_called_once()
        self.assertEqual(execute.call_args.args[1][4].obj["doctors"]["span"], 2)
        draft = execute.call_args.args[1][4].obj
        self.assertEqual(draft["doctors"]["dates"], ["2026-12-11"])
        client.update(slot=sunday.date(), host=host, checked_at=sunday, result=draft)
        await rec.collect(sunday + timedelta(hours=1))
        login.assert_awaited_once_with(1)
        monday = sunday + timedelta(days=1)
        pending = next(rec.projects(monday, sunday, True))
        self.assertEqual(pending["status"], "pending")
        self.assertTrue(pending["preliminary"])
        self.assertEqual(pending["result"], draft)
        await rec.collect(monday)
        final = execute.call_args.args[1][4].obj
        self.assertEqual(final["doctors"], {"dates": ["2026-12-11", "2026-12-13"], "span": 3})

    def test_calendar_week_crossing_month(self):
        start, end = date(2026, 11, 30), date(2026, 12, 6)
        rows = [dict(row(1), assignment_local_date="2026-11-29"),
                dict(row(1), assignment_local_date="2026-11-30"),
                row(1), row(6), row(7)]
        result = rec.summarize(rows, start, end)
        self.assertEqual(result["doctors"], {
            "dates": ["2026-11-30", "2026-12-01", "2026-12-06"], "span": 7,
        })

    @patch.object(rec.db, "execute")
    def test_retention_moves_at_monday_midnight_samara(self, execute):
        monday = datetime(2026, 12, 13, 20, tzinfo=timezone.utc)
        before = rec.available_weeks(monday - timedelta(seconds=1))
        after = rec.available_weeks(monday)
        self.assertEqual(before[0], date(2026, 12, 7))
        self.assertEqual(after, [date(2026, 12, 14), date(2026, 12, 7), date(2026, 11, 30),
                                 date(2026, 11, 23), date(2026, 11, 16)])
        rec.prune_reports(after[-1])
        self.assertIn("slot <= %s", execute.call_args.args[0])
        self.assertEqual(execute.call_args.args[1], (date(2026, 11, 16),))

    @patch.object(rec.db, "execute")
    @patch.object(rec.db, "query")
    @patch.object(rec.db, "now")
    @patch.object(rec.collector, "report_client", new_callable=AsyncMock)
    async def test_manual_refresh_before_scheduled_run(self, login, now, query, execute):
        week = date(2026, 12, 7)
        wednesday = datetime(2026, 12, 9, 15, tzinfo=rec.SAMARA)
        now.return_value = wednesday
        host = rec.PROJECTS[2][0]
        client = dict(id=1, base_url="https://" + host, enabled=True, slot=None)
        query.return_value = [client]
        login.return_value.host = host
        login.return_value._get_json.return_value = {"assignments": [row(8), row(9), row(10)]}
        state = {"running": True, "updated": 0, "failed": 0}
        await rec.collect_manually(week, state)
        params = execute.call_args.args[1]
        result = params[4].obj
        self.assertEqual(params[1], date(2026, 12, 14))
        self.assertTrue(params[5])
        self.assertTrue(result["preliminary"])
        self.assertEqual(result["doctors"], {"dates": ["2026-12-08"], "span": 1})
        self.assertEqual(state, {"running": False, "updated": 1, "failed": 0})

        client.update(slot=params[1], host=host, checked_at=wednesday, result=result)
        sunday = datetime(2026, 12, 13, 11, tzinfo=rec.SAMARA)
        monday = sunday + timedelta(days=1)
        self.assertEqual(list(rec.projects(wednesday, sunday, False))[2]["status"], "ready")
        scheduled = list(rec.projects(monday, sunday, True))[2]
        self.assertEqual(scheduled["status"], "pending")
        self.assertEqual(scheduled["result"], result)
        await rec.collect(monday)
        self.assertEqual(execute.call_args.args[1][4].obj["through"], "2026-12-13")

    @patch.object(rec.db, "query")
    def test_existing_manual_report_excludes_collection_day(self, query):
        now = datetime(2026, 12, 16, 11, tzinfo=rec.SAMARA)
        sunday = now + timedelta(days=4)
        host = rec.PROJECTS[0][0]
        old_report = {
            "week_start": "2026-12-14", "version": rec.REPORT_VERSION,
            "through": "2026-12-16", "preliminary": True,
            "doctors": {"dates": ["2026-12-15", "2026-12-16"], "span": 2},
            "consultants": {"dates": ["2026-12-15"], "span": 2},
        }
        query.return_value = [dict(id=1, base_url="https://" + host, enabled=True,
                                   slot=date(2026, 12, 21), host=host, checked_at=now, result=old_report)]
        project = next(rec.projects(now, sunday, True))
        self.assertEqual(project["result_through"], "2026-12-15")
        for role in ("doctors", "consultants"):
            self.assertEqual(project["result"][role], {"dates": ["2026-12-15"], "span": 1})

    @patch.object(rec.db, "execute")
    @patch.object(rec.collector, "report_client", new_callable=AsyncMock)
    async def test_failed_manual_attempt_preserves_saved_result(self, login, execute):
        login.side_effect = rec.ServerBusyError("temporarily unavailable")
        slot = datetime(2026, 12, 14, 11, tzinfo=rec.SAMARA)
        item = {"id": 1, "host": rec.PROJECTS[0][0], "slot": slot}
        self.assertFalse(await rec.refresh_project(item, date(2026, 12, 7), date(2026, 12, 13),
                                                   slot, manual=True))
        execute.assert_not_called()

    @patch.object(rec.db, "execute")
    @patch.object(rec.db, "query")
    @patch.object(rec.collector, "report_client", new_callable=AsyncMock)
    async def test_unavailable_optimizer_is_retried(self, login, query, execute):
        sunday = datetime(2026, 12, 13, 11, tzinfo=rec.SAMARA)
        host = rec.PROJECTS[0][0]
        client = dict(id=1, base_url="https://" + host, enabled=True, slot=None)
        query.return_value = [client]
        login.side_effect = rec.ServerBusyError("temporarily unavailable")
        await rec.collect(sunday)
        record = execute.call_args.args[1][4].obj
        self.assertEqual(record["status"], "loading")
        client.update(slot=sunday.date(), host=host, checked_at=sunday, result=record)
        await rec.collect(sunday + timedelta(minutes=1))
        login.assert_awaited_once()
        await rec.collect(sunday + timedelta(minutes=2))
        self.assertEqual(login.await_count, 2)
