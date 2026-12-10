import os
import unittest
from unittest.mock import patch

from models import db

with patch.dict(os.environ, {"GRID_PURGE_TOKEN": ""}):
    with patch.object(db, "create_all"):
        import app as application


PURGE_TOKEN = "t" * 32


class GridPurgeRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = application.app.test_client()
        self.original_token = application.app.config["GRID_PURGE_TOKEN"]

    def tearDown(self):
        application.app.config["GRID_PURGE_TOKEN"] = self.original_token

    def test_purge_button_is_disabled_without_server_secret(self):
        application.app.config["GRID_PURGE_TOKEN"] = ""

        response = self.client.get("/grille_tps")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('id="vider-grilles"', page)
        self.assertIn("🗑️ Vider", page)
        self.assertIn("Configurez GRID_PURGE_TOKEN", page)
        self.assertIn("disabled", page)
        self.assertIn('id="purge-token" type="password"', page)

    def test_delete_requires_bearer_secret_and_clears_cache(self):
        application.app.config["GRID_PURGE_TOKEN"] = PURGE_TOKEN
        with (
            patch.object(application, "vider_grilles_qualification", return_value=2) as purge,
            patch.object(application.cache, "clear") as clear_cache,
        ):
            missing_token = self.client.delete("/api/grilles")
            invalid_token = self.client.delete(
                "/api/grilles",
                headers={"Authorization": "Bearer invalid"},
            )
            purge.assert_not_called()

            valid_token = self.client.delete(
                "/api/grilles",
                headers={"Authorization": f"Bearer {PURGE_TOKEN}"},
            )

        self.assertEqual(missing_token.status_code, 401)
        self.assertEqual(invalid_token.status_code, 401)
        self.assertEqual(valid_token.status_code, 200)
        self.assertIn("2 lignes", valid_token.get_json()["message"])
        purge.assert_called_once_with()
        clear_cache.assert_called_once_with()

    def test_delete_is_disabled_when_server_secret_is_missing(self):
        application.app.config["GRID_PURGE_TOKEN"] = ""

        with patch.object(application, "vider_grilles_qualification") as purge:
            response = self.client.delete(
                "/api/grilles",
                headers={"Authorization": f"Bearer {PURGE_TOKEN}"},
            )

        self.assertEqual(response.status_code, 503)
        purge.assert_not_called()


if __name__ == "__main__":
    unittest.main()
