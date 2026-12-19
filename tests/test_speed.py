"""Speed-up changes: session cache, nearby rating query, photo ETag, lightweight notification badge.
Sabse zaroori: live location pehle ki tarah turant search mein dikhti rahe (kuch bhi stale na ho)."""
import io
from unittest import mock

import db
from conftest import H, admin_client, insert_booking, new_client, register_companion, signup_customer


def _active_companion(app_module, google, email="c@x.com", phone="9000000001", **extra):
    c = new_client(app_module.app)
    r = register_companion(c, google(email), phone=phone, **extra)
    assert r.status_code == 200
    cid = r.get_json()["companion_id"]
    db._exec("UPDATE companion SET status='Active', is_available=TRUE, background_check='Passed' WHERE companion_id=%s", (cid,))
    return c, cid


# ---------- session cache ----------
def test_session_lookup_is_cached_but_location_is_not(app_module, google):
    c, cid = _active_companion(app_module, google)
    cust = new_client(app_module.app)

    loads = []
    real = db._load_companion_session
    with mock.patch.object(db, "_load_companion_session", lambda i: (loads.append(i), real(i))[1]):
        for lat, lng in ((19.07, 72.87), (28.61, 77.20), (12.97, 77.59)):
            assert c.post("/api/companion/location", json={"latitude": lat, "longitude": lng}, headers=H).status_code == 200
            # Har ping ke turant baad search mein nayi location dikhni chahiye (location par koi cache nahi)
            assert len(cust.get(f"/api/companions/nearby?lat={lat}&lng={lng}").get_json()) == 1
    assert len(loads) == 1  # 3 requests, session lookup sirf ek baar DB gaya


def test_admin_suspend_takes_effect_immediately_despite_cache(app_module, google):
    c, cid = _active_companion(app_module, google)
    assert c.post("/api/companion/location", json={"latitude": 28.6, "longitude": 77.2}, headers=H).status_code == 200  # cache garam
    assert admin_client(app_module.app).post(f"/api/admin/companions/{cid}/suspend", headers=H).status_code == 200
    assert c.post("/api/companion/location", json={"latitude": 28.6, "longitude": 77.2}, headers=H).status_code == 401


def test_customer_deactivate_blocks_immediately(app_module, google):
    cust = new_client(app_module.app)
    assert signup_customer(cust, google("u@x.com")).status_code == 200
    assert cust.get("/api/me").get_json()["logged_in"] is True            # cache garam
    assert cust.post("/api/account/deactivate", json={"role": "customer"}, headers=H).status_code == 200
    assert cust.get("/api/me").get_json()["logged_in"] is False


def test_status_page_data_is_always_fresh(app_module, google):
    c, cid = _active_companion(app_module, google)
    assert c.get(f"/api/companions/{cid}/status").get_json()["is_available"] == 1
    r = c.post(f"/api/companions/{cid}/availability", json={"is_available": False}, headers=H)
    assert r.status_code == 200
    assert c.get(f"/api/companions/{cid}/status").get_json()["is_available"] == 0   # cache ne purana nahi dikhaya


# ---------- nearby: rating sort + fields (query badli nahi - sirf behaviour lock) ----------
def test_nearby_rating_sort_and_fields(app_module, google):
    _, c1 = _active_companion(app_module, google, "a@x.com", "9000000001")
    _, c2 = _active_companion(app_module, google, "b@x.com", "9000000002")
    _, c3 = _active_companion(app_module, google, "n@x.com", "9000000003")   # koi rating nahi
    cust = new_client(app_module.app)
    signup_customer(cust, google("u@x.com"))
    cuid = db._exec("SELECT customer_id FROM customer", fetch="one")["customer_id"]

    def rate(cid, stars, day_offset):
        b = insert_booking(cid, cuid, "10:00", "11:00", status="Completed")
        db._exec("UPDATE booking SET rating=%s WHERE booking_id=%s", (stars, b))

    rate(c1, 5, 0); rate(c1, 4, 1)      # avg 4.5, 2 reviews
    rate(c2, 3, 0)                       # avg 3.0, 1 review
    # c2 ko c1 se zyada paas kar do - distance sort mein c2 pehle, rating sort mein c1 pehle
    db._exec("UPDATE companion SET latitude=28.6200, longitude=77.2100 WHERE companion_id=%s", (c1,))
    db._exec("UPDATE companion SET latitude=28.6101, longitude=77.2001 WHERE companion_id=%s", (c2,))
    db._exec("UPDATE companion SET latitude=28.6150, longitude=77.2050 WHERE companion_id=%s", (c3,))

    by_dist = cust.get("/api/companions/nearby?lat=28.61&lng=77.20").get_json()
    by_rate = cust.get("/api/companions/nearby?lat=28.61&lng=77.20&sort=rating").get_json()
    assert [r["companion_id"] for r in by_dist][0] == c2
    assert [r["companion_id"] for r in by_rate][0] == c1
    top = by_rate[0]
    assert float(top["avg_rating"]) == 4.5 and top["review_count"] == 2
    assert float(top["rating_score"]) == db.bayesian_score(4.5, 2)
    none = next(r for r in by_rate if r["companion_id"] == c3)
    assert none["avg_rating"] is None and none["review_count"] == 0 and float(none["rating_score"]) == 4.0
    assert {"current_status", "shifts", "day_status", "free_windows", "distance_km"} <= set(top)


# ---------- photo: ETag / 304 ----------
def test_photo_etag_returns_304(app_module, google):
    c = new_client(app_module.app)
    form = {"credential": google("p@x.com"), "full_name": "P", "dob": "1995-05-05", "gender": "Female", "phone": "9000000009",
            "city": "Delhi", "latitude": "28.61", "longitude": "77.20", "hourly_rate": "200",
            "id_proof_type": "Aadhar", "id_proof_number": "123412341234", "consent": "true",
            "photo": (io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"x" * 200), "me.png", "image/png")}
    cid = c.post("/api/companions", data=form, headers=H, content_type="multipart/form-data").get_json()["companion_id"]
    first = c.get(f"/api/companions/{cid}/photo")
    assert first.status_code == 200 and first.headers["ETag"] and "max-age=3600" in first.headers["Cache-Control"]
    again = c.get(f"/api/companions/{cid}/photo", headers={"If-None-Match": first.headers["ETag"]})
    assert again.status_code == 304 and not again.data


# ---------- notification badge ----------
def test_notification_count_only(app_module, google):
    cust = new_client(app_module.app)
    signup_customer(cust, google("u@x.com"))
    cuid = db._exec("SELECT customer_id FROM customer", fetch="one")["customer_id"]
    db.add_notification("Customer", cuid, "hello", "/dashboard")
    light = cust.get("/api/notifications?role=customer&count_only=1").get_json()
    assert light == {"unread": 1}
    full = cust.get("/api/notifications?role=customer").get_json()
    assert full["unread"] == 1 and len(full["items"]) == 1
