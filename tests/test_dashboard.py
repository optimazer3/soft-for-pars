from unittest import TestCase
from unittest.mock import patch

from app import main


class DashboardTests(TestCase):
    def test_dashboard_returns_saved_kpis_for_latest_and_selected_day(self):
        day = main.db.now().date()
        kpi = {
            "sales_amount": {"current": 4512996},
            "average_check": {"current": 22909, "plan": 25022},
            "selection_to_own_order": {"current": 52.8, "plan": 55.2},
            "vtl_orders_count": {"current": 88},
        }

        def query(sql, params=None):
            if "FROM app.clients" in sql:
                return [{"id": 1}]
            if "FROM app.snapshots" in sql:
                keys, _, _ = params
                return [{"client_id": 1, "day": day, "extras": {},
                         "kpi": {k: kpi[k] for k in keys if k in kpi}}]
            return []

        with patch.object(main.db, "query", query), patch.object(
            main.db, "get_settings", return_value={"schedule_enabled": False}
        ):
            for selected in (None, day):
                with self.subTest(day=selected):
                    result = main.dashboard(selected)
                    self.assertEqual(result["clients"][0]["snapshot"]["kpi"], kpi)
