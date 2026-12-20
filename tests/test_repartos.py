import json
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import db
from assistant_service import execute_assistant_command, looks_like_route_command
from routing_service import build_google_maps_leg_url, build_optimized_route
from voice_parser import parse_deliveries_heuristic


class TestArielRepartos(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "GOOGLE_MAPS_API_KEY": ""})
        env.start()
        self.addCleanup(env.stop)
        self.tmpdir = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmpdir.name
        db.init_db()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_parse_single_cordoba_voice_order(self):
        text = "Av. Colón 2450, entregar de 14 a 16 hs, cliente Juan Perez, cobra 35 mil en efectivo, perfil Córdoba Hogar, tel 3516123456"
        items = parse_deliveries_heuristic(text, known_profiles=["Córdoba Hogar", "Perfil Principal"], default_date="2026-12-15")
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertIn("Colón 2450", it["address_raw"])
        self.assertEqual(it["time_from"], "14:00")
        self.assertEqual(it["time_to"], "16:00")
        self.assertEqual(it["time_slot"], "siesta")
        self.assertEqual(it["amount_ars"], 35000)
        self.assertEqual(it["payment_status"], "contra_entrega")
        self.assertEqual(it["facebook_profile"], "Córdoba Hogar")
        self.assertEqual(it["customer_name"], "Juan Perez")
        self.assertEqual(it["customer_phone"], "3516123456")

    def test_parse_multi_orders_gran_cordoba(self):
        text = (
            "Av. Rafael Núñez 4150 de 10 a 12 cliente María ya pagó\n"
            "Av. Bodereau 8200 Villa Allende entre 17 y 19 cobra 42500"
        )
        items = parse_deliveries_heuristic(text, default_date="2026-12-15")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["time_slot"], "manana")
        self.assertEqual(items[0]["payment_status"], "pagado")
        self.assertEqual(items[1]["locality"], "Villa Allende")
        self.assertEqual(items[1]["time_slot"], "tarde")
        self.assertEqual(items[1]["amount_ars"], 42500)

    def test_route_respects_time_slots_and_splits_google_maps_legs(self):
        settings = db.get_settings()
        # Create 12 deliveries: 2 tarde, 10 manana -> manana must come first, and Google Maps legs must split 10 + 2
        created = []
        for i in range(10):
            d = db.create_delivery(
                {
                    "delivery_date": "2026-12-15",
                    "address_raw": f"Calle Mañana {100 + i}",
                    "locality": "Córdoba",
                    "lat": -31.41 - (i * 0.005),
                    "lng": -64.18 - (i * 0.004),
                    "geocode_status": "ok",
                    "time_from": "10:00",
                    "time_to": "12:00",
                    "time_slot": "manana",
                }
            )
            created.append(d)
        for j in range(2):
            d = db.create_delivery(
                {
                    "delivery_date": "2026-12-15",
                    "address_raw": f"Calle Tarde {200 + j}",
                    "locality": "Villa Allende",
                    "lat": -31.295 - (j * 0.004),
                    "lng": -64.295,
                    "geocode_status": "ok",
                    "time_from": "17:00",
                    "time_to": "19:00",
                    "time_slot": "tarde",
                }
            )
            created.append(d)

        route = build_optimized_route(created, settings, persist_order=True, use_live_osrm=False)
        self.assertEqual(route["total_stops"], 12)
        # 10 manana stops split into 9 + 1 (returning to base) + 2 tarde stops (returning to base) = 3 legs
        self.assertEqual(len(route["legs"]), 3)
        self.assertEqual(route["legs"][0]["stop_count"], 9)
        self.assertEqual(route["legs"][1]["stop_count"], 1)
        self.assertEqual(route["legs"][2]["stop_count"], 2)
        self.assertTrue(route["legs"][1]["includes_return_to_base"])
        self.assertIn("destination=-31.462631,-64.153703", route["legs"][2]["google_maps_url"])
        # First 10 stops must all be 'manana', last 2 must be 'tarde'
        self.assertTrue(all(s["time_slot"] == "manana" for s in route["ordered_stops"][:10]))
        self.assertTrue(all(s["time_slot"] == "tarde" for s in route["ordered_stops"][10:]))
        self.assertTrue(route["legs"][0]["google_maps_url"].startswith("https://www.google.com/maps/dir/?"))

    def test_google_maps_url_format(self):
        url = build_google_maps_leg_url(
            "-31.416687,-64.183419",
            [
                {"lat": -31.40, "lng": -64.19},
                {"lat": -31.38, "lng": -64.22},
            ],
        )
        self.assertIn("origin=-31.416687,-64.183419", url)
        self.assertIn("destination=-31.380000,-64.220000", url)
        self.assertIn("waypoints=-31.400000,-64.190000", url)

    def test_history_filters_and_profile_summary(self):
        db.create_delivery(
            {
                "delivery_date": "2026-12-10",
                "address_raw": "Av. Colón 1200",
                "customer_name": "Carlos",
                "facebook_profile": "Córdoba Hogar",
                "amount_ars": 25000,
                "status": "entregado",
            }
        )
        db.create_delivery(
            {
                "delivery_date": "2026-12-15",
                "address_raw": "Bv. Chacabuco 500",
                "customer_name": "Lucía",
                "facebook_profile": "Perfil Principal",
                "amount_ars": 18000,
                "status": "pendiente",
            }
        )
        db.create_delivery(
            {
                "delivery_date": "2026-12-15",
                "address_raw": "Av. Vélez Sarsfield 900",
                "customer_name": "Pedro",
                "facebook_profile": "Perfil Principal",
                "amount_ars": 30000,
                "payment_status": "pagado",
                "status": "cancelado",
            }
        )

        all_hist = db.list_deliveries_history()
        self.assertEqual(all_hist["summary"]["total"], 3)
        self.assertEqual(all_hist["summary"]["delivered"], 1)
        self.assertEqual(all_hist["summary"]["cancelled"], 1)
        self.assertEqual(all_hist["summary"]["collected_ars"], 25000)
        self.assertEqual(all_hist["summary"]["pending_ars"], 18000)

        only_hogar = db.list_deliveries_history(facebook_profile="Córdoba Hogar")
        self.assertEqual(only_hogar["summary"]["total"], 1)
        self.assertEqual(only_hogar["deliveries"][0]["customer_name"], "Carlos")

        by_search = db.list_deliveries_history(query="Chacabuco")
        self.assertEqual(by_search["summary"]["total"], 1)
        self.assertEqual(by_search["deliveries"][0]["customer_name"], "Lucía")

    def test_archive_clear_route_and_delete_day(self):
        d1 = db.create_delivery(
            {
                "delivery_date": "2026-12-19",
                "address_raw": "Av. Colón 100",
                "status": "entregado",
                "route_order": 1,
            }
        )
        d2 = db.create_delivery(
            {
                "delivery_date": "2026-12-19",
                "address_raw": "Av. Colón 200",
                "status": "pendiente",
                "route_order": 2,
            }
        )
        # Clear route order keeps both active
        self.assertEqual(db.clear_route_order("2026-12-19"), 2)
        active = db.list_deliveries("2026-12-19")
        self.assertEqual(len(active), 2)
        self.assertTrue(all(x["route_order"] == 0 for x in active))

        # Archive only completed keeps pending visible in Dashboard, both stay in History
        self.assertEqual(db.archive_deliveries_for_date("2026-12-19", scope="done"), 1)
        self.assertEqual(len(db.list_deliveries("2026-12-19")), 1)
        self.assertEqual(db.list_deliveries_history(status="archivado")["summary"]["total"], 1)

        # Delete remaining active pending
        self.assertEqual(db.delete_deliveries_for_date("2026-12-19", scope="all"), 1)
        self.assertEqual(len(db.list_deliveries("2026-12-19")), 0)
        # Archived delivery still preserved in History
        self.assertEqual(db.list_deliveries_history(status="archivado")["summary"]["total"], 1)
        self.assertEqual(db.list_deliveries_history(status="archivado")["deliveries"][0]["id"], d1["id"])
        self.assertIsNone(db.get_delivery(d2["id"]))

    def test_route_eta_departure_and_approx_flag(self):
        from routing_service import _clean_street_prefix, _strip_house_number

        self.assertEqual(_clean_street_prefix("Calle Bedoya 650"), "Bedoya 650")
        self.assertEqual(_strip_house_number("Calle Bedoya 650 Piso 2"), "Bedoya")

        settings = db.get_settings()
        stops = [
            db.create_delivery(
                {
                    "delivery_date": "2026-12-19",
                    "address_raw": "Av. Hipólito Yrigoyen 325",
                    "lat": -31.425,
                    "lng": -64.187,
                    "geocode_status": "ok",
                    "time_from": "09:00",
                    "time_to": "11:00",
                    "time_slot": "manana",
                }
            ),
            db.create_delivery(
                {
                    "delivery_date": "2026-12-19",
                    "address_raw": "Calle Bedoya 650",
                    "lat": -31.396,
                    "lng": -64.179,
                    "geocode_status": "approx",
                    "time_from": "13:00",
                    "time_to": "15:00",
                    "time_slot": "siesta",
                }
            ),
        ]
        morning = datetime(2026, 12, 19, 7, 0, tzinfo=db.TZ)
        route = build_optimized_route(stops, settings, persist_order=False, now=morning, use_live_osrm=False)
        self.assertTrue(route["suggested_departure"].startswith("08:"))
        self.assertEqual(route["ordered_stops"][0]["eta_time"], "09:00")
        self.assertEqual(route["ordered_stops"][1]["eta_time"], "13:00")
        self.assertEqual(route["approx_count"], 1)
        self.assertTrue(route["ordered_stops"][1]["is_approx"])

        route_manual = build_optimized_route(
            stops, settings, persist_order=False, departure_time="10:00", now=morning, use_live_osrm=False,
        )
        self.assertEqual(route_manual["suggested_departure"], "10:00")
        self.assertTrue(route_manual["ordered_stops"][0]["eta_time"] > "10:00")

    def test_today_advances_with_cordoba_time_even_after_the_delivery_window(self):
        item = db.create_delivery({
            "delivery_date": "2026-12-19", "address_raw": "Bedoya 650",
            "lat": -31.396, "lng": -64.179, "time_from": "10:00", "time_to": "11:00",
        })
        settings = db.get_settings()
        def preview(hour, minute, manual=""):
            now = datetime(2026, 12, 19, hour, minute, 33, tzinfo=db.TZ)
            return build_optimized_route(
                [item], settings, now=now, departure_time=manual, persist_order=False, use_live_osrm=False,
            )
        route = preview(14, 47)
        self.assertEqual(route["suggested_departure"], "14:47")
        self.assertEqual(route["legs"][0]["departure_window_from"], "14:47")
        self.assertEqual(route["legs"][0]["departure_window_to"], "14:47")
        self.assertIn("Salir ahora", route["legs"][0]["departure_window_label"])
        self.assertEqual(route["late_count"], 1)
        later = preview(14, 48)
        self.assertGreater(later["estimated_end_time"], route["estimated_end_time"])
        self.assertGreater(later["estimated_return_time"], route["estimated_return_time"])
        self.assertEqual(preview(15, 12, "08:00")["suggested_departure"], "15:12")
        self.assertEqual(preview(15, 12, "17:40")["suggested_departure"], "17:40")
        night = preview(23, 59)
        self.assertEqual(night["ordered_stops"][0]["eta_day_offset"], 1)
        self.assertEqual(night["legs"][0]["return_day_offset"], 1)
        self.assertEqual(db.get_delivery(item["id"]), item)

    def test_current_time_only_constrains_today_and_shifts_do_not_overlap(self):
        now = datetime(2026, 12, 19, 14, 47, tzinfo=db.TZ)
        settings = db.get_settings()
        stops = [
            {"status": "pendiente", "lat": -31.39, "lng": -64.18, "time_slot": "manana"},
            {"status": "pendiente", "lat": -31.40, "lng": -64.19, "time_from": "15:00", "time_to": "16:00"},
            {"status": "pendiente", "lat": -31.42, "lng": -64.20, "time_from": "19:00", "time_to": "20:00"},
        ]
        def preview(day):
            return build_optimized_route(
                [dict(stop, delivery_date=day, address_raw=f"Bedoya {650+i}") for i, stop in enumerate(stops)], settings,
                persist_order=False, use_live_osrm=False, now=now,
            )
        route = preview("2026-12-19")
        self.assertEqual(route["suggested_departure"], "14:47")
        self.assertEqual(route["ordered_stops"][0]["eta_status"], "tarde")
        self.assertEqual(route["shift_count"], 2)
        self.assertGreaterEqual(route["legs"][1]["departure_window_from"], route["legs"][0]["return_time"])
        for day in ("2026-12-18", "2026-12-20"):
            other = preview(day)
            self.assertLess(other["suggested_departure"], "09:00")
            self.assertEqual(other["shift_count"], 3)

    def test_assistant_command_cancel_and_deliver_rebuilds_route(self):
        settings = db.get_settings()
        d1 = db.create_delivery(
            {
                "delivery_date": "2026-12-19",
                "customer_name": "Sofía Gómez",
                "address_raw": "Av. Hipólito Yrigoyen 325",
                "lat": -31.425,
                "lng": -64.187,
                "geocode_status": "ok",
                "time_from": "09:00",
                "time_to": "11:00",
                "time_slot": "manana",
                "route_order": 1,
            }
        )
        d2 = db.create_delivery(
            {
                "delivery_date": "2026-12-19",
                "customer_name": "Juan Pérez",
                "address_raw": "Av. Colón 2450",
                "lat": -31.404,
                "lng": -64.212,
                "geocode_status": "ok",
                "time_from": "10:00",
                "time_to": "12:00",
                "time_slot": "manana",
                "route_order": 2,
            }
        )
        d3 = db.create_delivery(
            {
                "delivery_date": "2026-12-19",
                "customer_name": "Lucas Sosa",
                "address_raw": "Av. Rafael Núñez 4150",
                "lat": -31.364,
                "lng": -64.234,
                "geocode_status": "ok",
                "time_from": "16:00",
                "time_to": "18:00",
                "time_slot": "tarde",
                "route_order": 3,
            }
        )

        # Cancel Juan Pérez by name -> route shrinks from 3 to 2
        res_cancel = execute_assistant_command("Canceló Juan Pérez", "2026-12-19", settings)
        self.assertEqual(db.get_delivery(d2["id"])["status"], "cancelado")
        self.assertEqual(res_cancel["route"]["total_stops"], 2)

        # Deliver parada 1 (Sofía) -> route shrinks from 2 to 1 (only Lucas)
        res_deliv = execute_assistant_command("Ya entregué la parada 1", "2026-12-19", settings)
        self.assertEqual(db.get_delivery(d1["id"])["status"], "entregado")
        self.assertEqual(res_deliv["route"]["total_stops"], 1)
        self.assertEqual(res_deliv["route"]["ordered_stops"][0]["id"], d3["id"])

    def test_route_with_gps_origin_override(self):
        settings = db.get_settings()
        stops = [
            db.create_delivery(
                {
                    "delivery_date": "2026-12-19",
                    "address_raw": "Av. Colón 2450",
                    "lat": -31.404,
                    "lng": -64.212,
                    "geocode_status": "ok",
                    "time_from": "10:00",
                    "time_to": "12:00",
                    "time_slot": "manana",
                }
            )
        ]
        gps = {"lat": -31.420000, "lng": -64.190000, "address": "Mi ubicación actual (GPS)"}
        route = build_optimized_route(stops, settings, persist_order=False, use_live_osrm=False, origin_override=gps)
        self.assertTrue(route["origin"]["is_gps"])
        self.assertNotIn("origin=", route["legs"][0]["google_maps_url"])
        self.assertIn("dir_action=navigate", route["ordered_stops"][0]["maps_single_url"])
        self.assertEqual(route["base"]["address"], "Misswapas, Córdoba, Argentina")

    def test_maps_request_uses_only_selected_pending_stops_even_with_ai(self):
        date = "2026-12-19"
        for i, status in enumerate(("pendiente", "en_camino", "cancelado", "entregado", "pendiente")):
            db.create_delivery({
                "delivery_date": date if i != 4 else "2026-12-20",
                "address_raw": f"Bedoya {650 + i}",
                "lat": -31.39 + i * 0.001, "lng": -64.18, "status": status,
            })
        before = db.list_deliveries(date)
        settings = {**db.get_settings(), "ai_api_key": "test"}
        with patch("assistant_service._ai_plan") as ai, patch("routing_service._fetch_osrm_route") as osrm:
            for text in ("dame links de maps", "Dame los links de Google Maps.", "¿Me pasás el link del mapa?", "Maps"):
                with self.subTest(text=text):
                    self.assertTrue(looks_like_route_command(text))
                    res = execute_assistant_command(text, date, settings, mobile_maps=True)
                    self.assertEqual(res["actions_done"], [])
                    self.assertIn("2 paradas", res["reply"])
                    self.assertIn("19/12/2026", res["reply"])
                    self.assertTrue(res["show_route_links"])
                    stops = res["route"]["ordered_stops"]
                    self.assertEqual({s["address_raw"] for s in stops}, {"Bedoya 650", "Bedoya 651"})
                    for stop in stops:
                        self.assertIn("dir_action=navigate", stop["maps_single_url"])
            ai.assert_not_called()
            osrm.assert_not_called()
        self.assertEqual(before, db.list_deliveries(date))

    def test_maps_request_empty_and_unlocated(self):
        date = "2026-12-20"
        settings = db.get_settings()
        empty = execute_assistant_command("dame links de maps", date, settings)
        self.assertFalse(empty["show_route_links"])
        self.assertIn("No hay entregas pendientes", empty["reply"])
        self.assertNotIn("listo", empty["reply"])
        db.create_delivery({"delivery_date": date, "address_raw": "Colón 1234 & Norte", "geocode_status": "failed"})
        missing = execute_assistant_command("dame links de maps", date, settings)
        self.assertTrue(missing["show_route_links"])
        self.assertIn("sin ubicar", missing["reply"])
        self.assertEqual(missing["route"]["legs"], [])
        url = urlparse(missing["route"]["unlocated_stops"][0]["maps_search_url"])
        self.assertEqual(url.path, "/maps/search/")
        self.assertEqual(parse_qs(url.query)["query"], ["Colón 1234 & Norte, Córdoba, Argentina"])

    def test_mobile_maps_preserves_stop_sequence_and_final_return(self):
        date = "2026-12-20"
        for i in range(10):
            db.create_delivery({
                "delivery_date": date, "address_raw": f"Bedoya {650 + i}",
                "lat": -31.39 + i * 0.001, "lng": -64.18, "geocode_status": "ok",
            })
        res = execute_assistant_command("dame links de maps", date, db.get_settings(), mobile_maps=True)
        route = res["route"]
        self.assertEqual(route["shift_count"], 1)
        self.assertEqual([leg["stop_count"] for leg in route["legs"]], [3, 3, 3, 1])
        points = []
        for leg in route["legs"]:
            url = urlparse(leg["google_maps_url"])
            self.assertEqual(url.netloc, "www.google.com")
            params = parse_qs(url.query)
            self.assertNotIn("origin", params)
            waypoints = params["waypoints"][0].split("|")
            self.assertLessEqual(len(waypoints), 3)
            points.extend(waypoints + params["destination"])
        expected = [f"{s['lat']:.6f},{s['lng']:.6f}" for s in route["ordered_stops"] + [route["base"]]]
        self.assertEqual(points, expected)

    def test_read_only_questions_and_numbered_stop_after_maps(self):
        date = "2026-12-20"
        settings = db.get_settings()
        first = db.create_delivery({"delivery_date": date, "address_raw": "Av. Colón 100",
                                    "time_from": "09:00", "time_to": "20:00", "lat": -31.40, "lng": -64.1})
        urgent = db.create_delivery({"delivery_date": date, "address_raw": "Bedoya 650",
                                     "time_from": "10:00", "time_to": "11:00", "lat": -31.42, "lng": -64.2})
        with patch("assistant_service._ai_plan") as ai:
            route = execute_assistant_command("Dame links de Maps", date, settings)["route"]
            self.assertEqual(route["ordered_stops"][0]["id"], urgent["id"])
            for question in ("Resumen", "¿Cuántas entregas canceladas hay?", "¿Cuál es la próxima parada?"):
                answer = execute_assistant_command(question, date, settings)
                self.assertFalse(answer["show_route_links"])
                self.assertEqual(answer["actions_done"], [])
                self.assertIn("Bedoya 650", answer["reply"])
            ai.assert_not_called()
        with patch("routing_service._fetch_osrm_route", return_value=None):
            execute_assistant_command("Ya entregué la parada 1", date, {**settings, "ai_api_key": ""})
        self.assertEqual(db.get_delivery(urgent["id"])["status"], "entregado")
        self.assertEqual(db.get_delivery(first["id"])["status"], "pendiente")

    def test_environment_key_and_model_stay_with_their_provider(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "demo-openai", "GEMINI_API_KEY": ""}):
            db.update_settings({"ai_provider": "gemini", "ai_model": "gemini-2.5-flash"})
            settings = db.get_settings()
            self.assertEqual((settings["ai_provider"], settings["ai_model"]), ("openai", "gpt-4o-mini"))
            with patch("assistant_service.urllib.request.urlopen") as remote:
                response = {"actions": [], "reply_note": "El recorrido sigue igual."}
                remote.return_value.__enter__.return_value.read.return_value = json.dumps({
                    "choices": [{"message": {"content": json.dumps(response)}}]
                }).encode()
                result = execute_assistant_command("¿Cómo está el recorrido?", "2026-12-19", settings,
                    history=[{"role": "user", "text": "Necesito organizar mis horarios."}])
                req = remote.call_args.args[0]
                self.assertEqual(req.full_url, "https://api.openai.com/v1/chat/completions")
                body = json.loads(req.data)
                self.assertEqual(body["model"], "gpt-4o-mini")
                self.assertIn("organizar mis horarios", body["messages"][1]["content"])
                self.assertEqual(result["engine"], "openai")
                self.assertEqual(result["reply"], response["reply_note"])
                self.assertFalse(result["actions_done"])
            saved = db.update_settings({"ai_api_key": "demo-gemini", "ai_provider": "gemini"})
            self.assertEqual(saved["ai_provider"], "gemini")
            self.assertEqual(saved["ai_api_key"], "demo-gemini")

    @patch("routing_service._fetch_osrm_route", return_value=None)
    def test_assistant_guides_loading_a_real_address(self, _osrm):
        date = "2026-12-19"
        settings = {**db.get_settings(), "ai_api_key": ""}
        greeting = execute_assistant_command("Hola", date, settings)
        self.assertIn("entregas", greeting["reply"])
        question = execute_assistant_command("Quiero agregar una entrega", date, settings)
        self.assertIn("calle", question["reply"])
        self.assertTrue(question["needs_input"])
        self.assertEqual(db.list_deliveries(date), [])
        geo = {"status": "ok", "lat": -31.41, "lng": -64.2, "formatted_address": "Av. Colón 2450", "locality": "Córdoba"}
        with patch("assistant_service.geocode_address", return_value=geo):
            result = execute_assistant_command("Av. Colón 2450, de 14 a 16, cobrar 35 mil", date, settings,
                history=[{"role": "assistant", "text": question["reply"]}])
        self.assertEqual(result["actions_done"][0]["type"], "add")
        self.assertEqual(len(db.list_deliveries(date)), 1)
        self.assertIn("Colón 2450", db.list_deliveries(date)[0]["address_raw"])

    @patch("routing_service._fetch_osrm_route", return_value=None)
    def test_assistant_clarifies_which_stop_and_uses_maps_order(self, _osrm):
        date = "2026-12-19"
        settings = {**db.get_settings(), "ai_api_key": ""}
        for i, address in enumerate(["Colón 2500", "Bedoya 650"]):
            db.create_delivery({"delivery_date": date, "customer_name": "Luis", "address_raw": address,
                                "lat": -31.4, "lng": -64.2, "amount_ars": 15000 + i * 2000,
                                "time_to": "11:00" if i else "20:00", "time_from": "10:00"})

        def ask(text, previous=None):
            history = [{"role": "assistant", "text": previous["reply"], "stop_id": previous.get("stop_id")}] if previous else None
            return execute_assistant_command(text, date, settings, history=history)

        for command in ("Quiero cancelar una entrega", "Cancelá Luis", "Quiero marcar una entrega como entregada"):
            result = ask(command)
            self.assertTrue(result["needs_input"], command)
            self.assertEqual(result["actions_done"], [])
        for text in ("No canceles la primera", "¿Ya está entregada la parada 2?", "¿Cuánto le cobro a la segunda?"):
            self.assertEqual(ask(text, result)["actions_done"], [])
        first = ask("¿Cuál es mi próxima parada?")
        self.assertIn("Bedoya", first["reply"])
        amount = ask("¿Y cuánto le cobro?", first)
        self.assertEqual("Luis · Cobrá $17.000", amount["reply"])
        self.assertEqual(ask("Pasame su link", amount)["map_stop"]["id"], first["map_stop"]["id"])
        self.assertIn("Colón 2500", ask("¿Y la segunda?", first)["reply"])
        self.assertFalse(ask("Luis", result)["actions_done"])
        self.assertFalse(ask("Belgrano 345", result)["actions_done"])
        self.assertEqual(len(db.list_deliveries(date)), 2)
        done = ask("La primera", result)
        self.assertEqual(done["actions_done"], [{"type": "deliver", "id": first["map_stop"]["id"]}])
        question = ask("Quiero cancelar una entrega")
        cancel = ask("La parada 1", question)
        self.assertEqual(cancel["actions_done"][0]["type"], "cancel")
        self.assertNotEqual(cancel["actions_done"][0]["id"], first["map_stop"]["id"])

    def test_assistant_full_conversation_commands(self):
        settings = db.get_settings()
        d1 = db.create_delivery(
            {
                "delivery_date": "2026-12-19",
                "customer_name": "Sofía Gómez",
                "address_raw": "Av. Hipólito Yrigoyen 325",
                "lat": -31.425,
                "lng": -64.187,
                "geocode_status": "ok",
                "time_from": "09:00",
                "time_to": "11:00",
                "time_slot": "manana",
                "amount_ars": 35000,
                "payment_status": "contra_entrega",
                "route_order": 1,
            }
        )
        d2 = db.create_delivery(
            {
                "delivery_date": "2026-12-19",
                "customer_name": "Laura Fernández",
                "address_raw": "Calle Bedoya 650",
                "lat": -31.396,
                "lng": -64.179,
                "geocode_status": "ok",
                "time_from": "13:00",
                "time_to": "15:00",
                "time_slot": "siesta",
                "amount_ars": 42000,
                "payment_status": "contra_entrega",
                "route_order": 2,
            }
        )

        # 1. Pregunta de resumen / cobro (no modifica nada, responde con datos reales)
        r_cobro = execute_assistant_command("¿Cuánto tengo para cobrar hoy?", "2026-12-19", settings)
        self.assertIn("$77.000", r_cobro["reply"])
        self.assertEqual(len(r_cobro["actions_done"]), 0)

        # 2. Pregunta de próxima parada
        r_next = execute_assistant_command("¿Cuál es la próxima parada?", "2026-12-19", settings)
        self.assertIn("Yrigoyen 325", r_next["reply"])

        # 3. Reprogramar por horario (NO debe duplicar la entrega!)
        r_resch = execute_assistant_command("Cambiá Bedoya 650 de 16 a 18", "2026-12-19", settings)
        self.assertEqual(len(db.list_deliveries("2026-12-19")), 2)
        updated_d2 = db.get_delivery(d2["id"])
        self.assertEqual(updated_d2["time_from"], "16:00")
        self.assertEqual(updated_d2["time_to"], "18:00")
        self.assertEqual(updated_d2["time_slot"], "tarde")
        self.assertIn("Reprogramé", r_resch["reply"])

        # 4. Marcar pagado por nombre
        r_paid = execute_assistant_command("Sofía ya pagó", "2026-12-19", settings)
        self.assertEqual(db.get_delivery(d1["id"])["payment_status"], "pagado")
        self.assertIn("Pagado", r_paid["reply"])

        # 5. Pedir links de Google Maps
        r_maps = execute_assistant_command("Dame los links de Google Maps", "2026-12-19", settings)
        self.assertTrue(r_maps["show_route_links"])
        self.assertTrue(len(r_maps["route"]["legs"]) >= 1)

        # 6. Entregar sin "ya " usando ordinal hablado
        r_del = execute_assistant_command("Entregué la primera", "2026-12-19", settings)
        self.assertEqual(db.get_delivery(d1["id"])["status"], "entregado")
        self.assertIn("entregada", r_del["reply"])

        # 7. Reabrir entregada
        r_reopen = execute_assistant_command("Reabrir Sofía Gómez", "2026-12-19", settings)
        self.assertEqual(db.get_delivery(d1["id"])["status"], "pendiente")
        self.assertIn("Volví a pendiente", r_reopen["reply"])

    def test_support_flow_detection_and_report_email_building(self):
        import base64
        from support_service import build_support_email, submit_support_report

        settings = db.get_settings()
        r_sup = execute_assistant_command("Hay un error en el mapa y necesito una mejora", "2026-12-20", settings)
        self.assertTrue(r_sup.get("start_support"))
        self.assertIn("Diego", r_sup["reply"])

        tiny_png = base64.b64encode(b"\x89PNG\r\n\x1a\nfakeimg").decode("ascii")
        res = submit_support_report(
            {
                "category": "Error / Falla",
                "description": "Al tocar el botón de mapa no abre la parada 2",
                "context_detail": "En Android desde el chat",
                "app_date": "2026-12-20",
                "device_info": "Android Chrome",
                "attachments": [{"filename": "captura1.png", "mime": "image/png", "data_base64": tiny_png}],
            },
            settings,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["target_email"], "ctapls2021@gmail.com")
        self.assertEqual(res["attachments_count"], 1)
        self.assertFalse(res["email_sent"])  # Sin SMTP configurado guarda igual en DB
        saved = db.list_support_reports()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["attachments_count"], 1)

        msg = build_support_email(
            saved[0],
            [{"filename": "captura1.png", "maintype": "image", "subtype": "png", "bytes": b"\x89PNG\r\n\x1a\nfakeimg"}],
            to_email="ctapls2021@gmail.com",
            from_email="ctapls2021@gmail.com",
        )
        self.assertEqual(msg["To"], "ctapls2021@gmail.com")
        self.assertIn("Error / Falla", msg["Subject"])
        self.assertEqual(len(list(msg.iter_attachments())), 1)


if __name__ == "__main__":
    unittest.main()
