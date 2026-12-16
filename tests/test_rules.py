from app.models import Driver, OrderRequest, Truck
from app.routing import route_single_order


def _make_driver(**overrides) -> Driver:
    base = dict(
        driver_id="D_TEST",
        name="Test Driver",
        licence_class="HMV",
        hazmat_certified=True,
        depot="BOM",
        hours_driven_today=1.0,
        on_duty=True,
        rating=4.5,
        assigned_order_id=None,
    )
    base.update(overrides)
    return Driver(**base)


def _make_truck(**overrides) -> Truck:
    base = dict(
        truck_id="T_TEST",
        type="14ft",
        capacity_kg=4000.0,
        capacity_m3=22.0,
        gvw_kg=7000.0,
        refrigerated=True,
        hazmat_approved=True,
        depot="BOM",
        status="available",
        assigned_order_id=None,
    )
    base.update(overrides)
    return Truck(**base)


def _make_order(**overrides) -> OrderRequest:
    # Pickup and drop very close to BOM depot (19.0760, 72.8777)
    base = dict(
        order_id="ORD_TEST",
        customer="Acme",
        pickup_lat=19.0800,
        pickup_lon=72.8800,
        drop_lat=19.1200,
        drop_lon=72.9000,
        weight_kg=500.0,
        volume_m3=2.0,
        temp_controlled=False,
        hazmat=False,
        priority="standard",
    )
    base.update(overrides)
    return OrderRequest(**base)


def test_rule_1_truck_maintenance_and_driver_off_duty_blocked():
    order = _make_order()
    # Maintenance truck fails
    a1, f1 = route_single_order(order, [_make_driver()], [_make_truck(status="maintenance")])
    assert a1 is None and f1 is not None
    assert f1.failed_rules[0].rule == "RULE_1_TRUCK_AVAILABILITY"

    # Off-duty driver fails
    a2, f2 = route_single_order(order, [_make_driver(on_duty=False)], [_make_truck()])
    assert a2 is None and f2 is not None
    assert f2.failed_rules[0].rule == "RULE_1_DRIVER_AVAILABILITY"

    # Already assigned driver fails
    a3, f3 = route_single_order(
        order, [_make_driver(assigned_order_id="OTHER")], [_make_truck()]
    )
    assert a3 is None and f3 is not None
    assert f3.failed_rules[0].rule == "RULE_1_DRIVER_AVAILABILITY"


def test_rule_2_capacity_weight_and_volume():
    driver = _make_driver()
    truck = _make_truck(capacity_kg=1000.0, capacity_m3=5.0)

    # Exceeds weight
    _, f_weight = route_single_order(_make_order(weight_kg=1200.0, volume_m3=3.0), [driver], [truck])
    assert f_weight is not None
    assert f_weight.failed_rules[0].rule == "RULE_2_CAPACITY"

    # Exceeds volume
    _, f_vol = route_single_order(_make_order(weight_kg=500.0, volume_m3=6.0), [driver], [truck])
    assert f_vol is not None
    assert f_vol.failed_rules[0].rule == "RULE_2_CAPACITY"


def test_rule_3_refrigerated_required_for_temp_controlled():
    driver = _make_driver()
    non_reefer = _make_truck(refrigerated=False)
    order = _make_order(temp_controlled=True)

    assignment, failure = route_single_order(order, [driver], [non_reefer])
    assert assignment is None and failure is not None
    assert failure.failed_rules[0].rule == "RULE_3_TEMPERATURE_CONTROL"


def test_rule_4_hazmat_requires_both_truck_and_driver():
    order = _make_order(hazmat=True)

    # Non-hazmat truck fails
    _, f_truck = route_single_order(
        order, [_make_driver(hazmat_certified=True)], [_make_truck(hazmat_approved=False)]
    )
    assert f_truck is not None
    assert f_truck.failed_rules[0].rule == "RULE_4_HAZMAT_TRUCK"

    # Non-hazmat driver fails
    _, f_driver = route_single_order(
        order, [_make_driver(hazmat_certified=False)], [_make_truck(hazmat_approved=True)]
    )
    assert f_driver is not None
    assert f_driver.failed_rules[0].rule == "RULE_4_HAZMAT_DRIVER"


def test_rule_5_heavy_truck_requires_hmv_licence():
    order = _make_order()
    heavy_truck = _make_truck(gvw_kg=11000.0)
    lmv_driver = _make_driver(licence_class="LMV")

    assignment, failure = route_single_order(order, [lmv_driver], [heavy_truck])
    assert assignment is None and failure is not None
    assert failure.failed_rules[0].rule == "RULE_5_HMV_LICENCE"


def test_rule_6_driver_and_truck_must_share_depot():
    order = _make_order()  # Pickup in BOM
    del_driver = _make_driver(depot="DEL")
    bom_truck = _make_truck(depot="BOM")

    assignment, failure = route_single_order(order, [del_driver], [bom_truck])
    assert assignment is None and failure is not None
    assert failure.failed_rules[0].rule == "RULE_1_DRIVER_AVAILABILITY"


def test_rule_7_nine_hour_daily_driving_cap():
    # Driver has 8.6 hours driven; even minimum 0.5h handling pushes total >= 9.1h
    tired_driver = _make_driver(hours_driven_today=8.6)
    truck = _make_truck()
    order = _make_order()

    assignment, failure = route_single_order(order, [tired_driver], [truck])
    assert assignment is None and failure is not None
    assert failure.failed_rules[0].rule == "RULE_7_MAX_DRIVING_HOURS"


def test_rule_8_pickup_must_be_within_100km_of_depot():
    # Coordinates in central Madhya Pradesh (> 400 km from any depot)
    remote_order = _make_order(
        pickup_lat=23.2599,
        pickup_lon=77.4126,
        drop_lat=23.3000,
        drop_lon=77.4500,
    )
    assignment, failure = route_single_order(remote_order, [_make_driver()], [_make_truck()])
    assert assignment is None and failure is not None
    assert failure.failed_rules[0].rule == "RULE_8_PICKUP_RADIUS"


def test_scoring_prefers_right_sized_truck_and_preserves_specialized_resources():
    order = _make_order(weight_kg=400.0, volume_m3=2.0, hazmat=False, temp_controlled=False, priority="express")

    mini_plain = _make_truck(
        truck_id="T_MINI", type="mini", capacity_kg=750.0, capacity_m3=4.0, gvw_kg=1800.0,
        refrigerated=False, hazmat_approved=False
    )
    big_hazmat = _make_truck(
        truck_id="T_BIG", type="20ft", capacity_kg=7000.0, capacity_m3=38.0, gvw_kg=12000.0,
        refrigerated=True, hazmat_approved=True
    )

    plain_top_driver = _make_driver(
        driver_id="D_PLAIN", licence_class="LMV", hazmat_certified=False, rating=4.9
    )
    hazmat_lower_driver = _make_driver(
        driver_id="D_HAZ", licence_class="HMV", hazmat_certified=True, rating=4.1
    )

    assignment, failure = route_single_order(
        order, [hazmat_lower_driver, plain_top_driver], [big_hazmat, mini_plain]
    )
    assert failure is None and assignment is not None
    assert assignment.truck.truck_id == "T_MINI"
    assert assignment.driver.driver_id == "D_PLAIN"