

def test_a_battery_reading_that_drops_out_keeps_a_banking_run_but_never_starts_one():
    from custom_components.house_energy.logic import comfort as cf
    assert cf.banking(True, 18, True, None, 22, 90) is not None
    assert cf.banking(True, 18, False, None, 22, 90) is None
