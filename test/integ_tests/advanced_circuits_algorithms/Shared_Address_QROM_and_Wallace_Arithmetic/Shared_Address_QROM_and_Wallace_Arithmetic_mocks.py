def pre_run_inject(mock_utils):
    mocker = mock_utils.Mocker()
    mock_utils.mock_default_device_calls(mocker)


def post_run(tb):
    assert tb.ref("qrom_superposition_l1_error") < 1e-11
    assert abs(tb.ref("qrom_ancilla_zero_prob") - 1.0) < 1e-12
    assert tb.ref("qrom_6b_l1_error") < 1e-11
    assert abs(tb.ref("qrom_6b_ancilla_zero_prob") - 1.0) < 1e-12
    assert tb.ref("qrom_6b_ancilla_count") <= 9
    assert tb.ref("ancilla_leakage_max") < 1e-12
    assert tb.ref("ccnot_6b_15col") <= 114
    assert tb.ref("qrom_6b_15col_ancillas") <= 9
    assert tb.ref("popcount7_qubits") == 11
    assert tb.ref("popcount7_ccnot") == 4
    assert abs(tb.ref("popcount7_shots_accuracy") - 1.0) < 1e-12
    assert tb.ref("adder3x2_qubits") == 10
    assert tb.ref("adder3x2_ccnot") == 4
    assert abs(tb.ref("adder3x2_shots_accuracy") - 1.0) < 1e-12
    assert tb.ref("e2e_qubits") == 13
    assert abs(tb.ref("qrom3_ancilla_zero_prob") - 1.0) < 1e-12
    assert tb.ref("e2e_l1_error") < 1e-11
