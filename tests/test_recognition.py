import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from app import recognition as rec


def row(day, state="queued", role="Врач"):
    return dict(assignment_local_date=f"2026-12-{day:02}", employee_role=role,
                audio_uploaded=state != "no_audio", analysis_state=state, return_date="returned")


class RecognitionTests(unittest.IsolatedAsyncioTestCase):
    def test_cutoff_and_distinct_dates(self):
        rows = [row(13), row(11), row(12, "no_audio"), row(12), row(13), row(14),
                row(10, role="CONSULTANT"), row(13, role="Консультант"),
                row(9, "no_dialogs", "Консультант"), row(8, role="Консультант")]
        result = rec.summarize(rows, date(2026, 12, 14))
        self.assertEqual(result["doctors"], {"dates": ["2026-12-13"], "span": 1})
        self.assertEqual(result["consultants"], {"dates": ["2026-12-10", "2026-12-13"], "span": 4})

    def test_history_only(self):
        for state in ("analyzed", "low_speech", "all_filtered", "stt_error", "not_processed"):
            rows = [row(9), row(10, state), dict(row(11), return_date=None),
                    dict(row(12), audio_uploaded=False), dict(row(13, None), processed=False)]
            result = rec.summarize(rows, date(2027, 1, 1))
            self.assertEqual(result["doctors"], {"dates": ["2026-12-13"], "span": 19})
            self.assertEqual(result["consultants"]["dates"], [])

    @patch.object(rec.db, "query")
    def test_schedule(self, query):
        query.return_value = [dict(id=i, base_url="https://" + host, enabled=True, slot=None)
                              for i, (host, _, _) in enumerate(reversed(rec.PROJECTS))]
        sunday = datetime(2026, 12, 13, 7, tzinfo=timezone.utc)
        self.assertEqual(rec.week_start(sunday - timedelta(seconds=1)).day, 6)
        self.assertEqual([p["status"] for p in rec.projects(sunday)], ["pending"] + ["waiting"] * 5)
        monday = sunday + timedelta(days=1)
        self.assertEqual([p["id"] for p in rec.projects(monday)], [5,4,3,2,1,0])
        self.assertEqual([p["slot"].hour for p in rec.projects(monday)], [11] * 6)

    @patch.object(rec.db, "execute")
    @patch.object(rec.db, "query")
    @patch.object(rec.collector, "report_client", new_callable=AsyncMock)
    async def test_only_due_and_no_repeat(self, login, query, execute):
        sunday = datetime(2026, 12, 13, 11, tzinfo=rec.SAMARA)
        host = rec.PROJECTS[0][0]
        login.return_value.host = host
        login.return_value._get_json.return_value = {"assignments": [row(11)]}
        client = dict(id=1, base_url="https://" + host, enabled=True, slot=None)
        query.return_value = [client, dict(client, id=2, base_url="https://odv.optmzr.ru")]
        await rec.collect(sunday)
        execute.assert_called_once()
        self.assertEqual(execute.call_args.args[1][-1].obj["doctors"]["span"], 2)
        client.update(slot=sunday.date(), host=host, checked_at=sunday, result={})
        await rec.collect(sunday + timedelta(hours=1))
        login.assert_awaited_once_with(1)
