from importlib import import_module
from pathlib import Path

import numpy as np
import pytest

from braket.circuits import Circuit
from braket.devices import LocalSimulator


@pytest.fixture
def ftqc(monkeypatch):
    example_dir = (
        Path(__file__).resolve().parents[2]
        / "examples/advanced_circuits_algorithms/Shared_Address_QROM_and_Wallace_Arithmetic"
    )
    monkeypatch.syspath_prepend(str(example_dir))
    return import_module("utils_ftqc_arithmetic")


def _extract_register_int(
    sv_idx: int, num_qubits: int, qpos: dict[int, int], reg: list[int]
) -> int:
    val = 0
    for bit_idx, q in enumerate(reg):
        bit = (sv_idx >> (num_qubits - 1 - qpos[q])) & 1
        val |= bit << bit_idx
    return val


def _assert_qrom_superposition_exact(
    qrom_circ: Circuit,
    addr_qubits: list[int],
    target_registers: list[list[int]],
    tables: list[list[int]],
    initial_targets: list[int] | None = None,
) -> float:
    n = len(addr_qubits)
    num_rows = len(tables[0])
    prep = Circuit()
    for q in addr_qubits:
        prep.h(q)
    for k, reg in enumerate(target_registers):
        init_val = 0 if initial_targets is None else initial_targets[k]
        for b, q in enumerate(reg):
            if (init_val >> b) & 1:
                prep.x(q)
            else:
                prep.i(q)

    full = prep + qrom_circ
    full.state_vector()
    sv = np.asarray(LocalSimulator().run(full, shots=0).result().values[0], dtype=complex)

    qubits = [int(q) for q in full.qubits]
    qpos = {q: idx for idx, q in enumerate(qubits)}
    used = set(addr_qubits) | {q for reg in target_registers for q in reg}
    anc_qubits = [q for q in qubits if q not in used]

    expected_sv = np.zeros_like(sv)
    amp = 1.0 / np.sqrt(1 << n)
    for m in range(1 << n):
        basis_bits = [0] * len(qubits)
        for b, q in enumerate(addr_qubits):
            basis_bits[qpos[q]] = (m >> b) & 1
        for k, reg in enumerate(target_registers):
            init_val = 0 if initial_targets is None else initial_targets[k]
            tbl_val = tables[k][m] if m < num_rows else 0
            out_val = init_val ^ tbl_val
            for b, q in enumerate(reg):
                basis_bits[qpos[q]] = (out_val >> b) & 1
        idx = 0
        for bit in basis_bits:
            idx = (idx << 1) | bit
        expected_sv[idx] = amp

    l1_err = float(np.sum(np.abs(sv - expected_sv)))
    assert l1_err < 1e-11

    if anc_qubits:
        anc_zero_prob = sum(
            float(abs(sv[i]) ** 2)
            for i in range(len(sv))
            if all(((i >> (len(qubits) - 1 - qpos[aq])) & 1) == 0 for aq in anc_qubits)
        )
        assert anc_zero_prob == pytest.approx(1.0, abs=1e-12)
    return l1_err


@pytest.mark.parametrize(
    ("table", "num_addr_bits"),
    [
        ([1], 1),
        ([0, 1], 1),
        ([5], 1),
        ([3], 3),
        ([0, 0, 0, 0], 2),
    ],
)
def test_qrom_small_and_single_row_edge_cases(ftqc, table, num_addr_bits):
    w = max(1, max(table).bit_length())
    circ = ftqc.build_shared_address_anf_qrom(table, num_addr_bits=num_addr_bits, bit_widths=w)
    addr = list(range(num_addr_bits))
    tgt = [list(range(num_addr_bits, num_addr_bits + w))]
    _assert_qrom_superposition_exact(circ, addr, tgt, [table])


def test_qrom_heterogeneous_partial_rows_and_nonzero_initial_target(ftqc):
    tables = [
        [3, 14, 7, 9, 0, 15, 2, 11, 6, 13, 4],
        [5, 2, 7, 1, 6, 3, 0, 4, 7, 2, 5],
        [1, 3, 0, 2, 3, 1, 2, 0, 1, 2, 3],
    ]
    widths = [4, 3, 2]
    circ = ftqc.build_shared_address_anf_qrom(tables, num_addr_bits=4, bit_widths=widths)

    assert circ.qubit_count == 16  # 4 addr + (4+3+2) target + 3 clean ancillas
    addr = [0, 1, 2, 3]
    tgts = [[4, 5, 6, 7], [8, 9, 10], [11, 12]]
    _assert_qrom_superposition_exact(circ, addr, tgts, tables)

    # Verify non-zero initial target state XOR accumulation |m>|y>|0> -> |m>|y ^ T[m]>|0>.
    small_tables = [[3, 6, 1, 7, 2], [2, 1, 3, 0, 2]]
    small_circ = ftqc.build_shared_address_anf_qrom(
        small_tables, num_addr_bits=3, bit_widths=[3, 2]
    )
    _assert_qrom_superposition_exact(
        small_circ, [0, 1, 2], [[3, 4, 5], [6, 7]], small_tables, initial_targets=[5, 3]
    )


def test_qrom_non_contiguous_registers(ftqc):
    tables = [[2, 5, 1, 7, 3], [1, 0, 3, 2, 1]]
    addr = [1, 4, 7]
    tgts = [[2, 8, 9], [5, 11]]
    circ = ftqc.build_shared_address_anf_qrom(
        tables,
        num_addr_bits=3,
        bit_widths=[3, 2],
        addr_qubits=addr,
        target_registers=tgts,
        ancilla_start=12,
    )
    _assert_qrom_superposition_exact(circ, addr, tgts, tables)


def test_qrom_6b_bounded_ancillas_and_ccnot(ftqc):
    # Single-bit 64-entry nonlinear truth table: exercises all 9 workspace ancillas (16 qubits live).
    tbl_1b = [(pow(m + 3, 5, 67) >> 2) & 1 for m in range(64)]
    circ_1b = ftqc.build_shared_address_anf_qrom(tbl_1b, num_addr_bits=6, bit_widths=1)
    assert circ_1b.qubit_count <= 16
    _assert_qrom_superposition_exact(circ_1b, list(range(6)), [[6]], [tbl_1b])

    # K=15 parallel 12-bit tables: CCNot count stays bounded <= 114 and ancillas <= 9.
    tables_15 = [
        [(((m + 1) * (k + 1) * 2654435761 ^ pow(m + 3 + k, 5, 67)) >> 3) & 0xFFF for m in range(64)]
        for k in range(15)
    ]
    circ_15 = ftqc.build_shared_address_anf_qrom(tables_15, num_addr_bits=6, bit_widths=12)
    ccnot_15 = sum(1 for ins in circ_15.instructions if ins.operator.name == "CCNot")
    anc_qubits_15 = {int(q) for q in circ_15.qubits} - set(range(6 + 15 * 12))
    assert 1 <= len(anc_qubits_15) <= 9
    assert ccnot_15 <= 114


def test_qrom_uncompute_flag(ftqc):
    table = [1, 3, 7, 2, 6, 4, 0, 5, 2, 7, 1, 4, 5, 0, 3, 6]
    c_clean = ftqc.build_shared_address_anf_qrom(table, num_addr_bits=4, bit_widths=3)
    c_dirty = ftqc.build_shared_address_anf_qrom(
        table, num_addr_bits=4, bit_widths=3, uncompute_ancillas=False
    )
    cc_clean = sum(1 for ins in c_clean.instructions if ins.operator.name == "CCNot")
    cc_dirty = sum(1 for ins in c_dirty.instructions if ins.operator.name == "CCNot")
    assert cc_dirty < cc_clean

    # Even without subset uncomputation, the target register holds exact T[m].
    sim = LocalSimulator()
    for m in (0, 5, 11, 15):
        prep = Circuit()
        for b in range(4):
            if (m >> b) & 1:
                prep.x(b)
            else:
                prep.i(b)
        for q in (4, 5, 6):
            prep.i(q)
        full = prep + c_dirty
        full.probability(target=[4, 5, 6])
        probs = np.asarray(sim.run(full, shots=0).result().values[0])
        expected_idx = sum(((table[m] >> b) & 1) << (2 - b) for b in range(3))
        assert probs[expected_idx] == pytest.approx(1.0, abs=1e-12)


@pytest.mark.parametrize("num_inputs", range(1, 10))
def test_wallace_popcount_exact_ccnot_and_values(ftqc, num_inputs):
    w_circ, out_qs = ftqc.build_wallace_popcount(num_inputs)
    n_ccnot = sum(1 for ins in w_circ.instructions if ins.operator.name == "CCNot")
    assert n_ccnot == num_inputs - num_inputs.bit_count()

    sim = LocalSimulator()
    samples = [0, (1 << num_inputs) - 1, sum(1 << b for b in range(0, num_inputs, 2))]
    if num_inputs <= 4:
        samples = list(range(1 << num_inputs))

    for val in set(samples):
        prep = Circuit()
        for b in range(num_inputs):
            if (val >> b) & 1:
                prep.x(b)
            else:
                prep.i(b)
        full = prep + w_circ
        full.probability(target=out_qs)
        probs = np.asarray(sim.run(full, shots=0).result().values[0])
        expected_pop = val.bit_count()
        expected_idx = sum(
            ((expected_pop >> b) & 1) << (len(out_qs) - 1 - b) for b in range(len(out_qs))
        )
        assert probs[expected_idx] == pytest.approx(1.0, abs=1e-12)


def test_wallace_popcount_non_contiguous(ftqc):
    input_qubits = [1, 3, 6, 8, 10]
    w_circ, out_qs = ftqc.build_wallace_popcount(5, input_qubits=input_qubits, ancilla_start=12)
    sim = LocalSimulator()
    val = 0b10111
    prep = Circuit()
    for b, q in enumerate(input_qubits):
        if (val >> b) & 1:
            prep.x(q)
        else:
            prep.i(q)
    full = prep + w_circ
    full.probability(target=out_qs)
    probs = np.asarray(sim.run(full, shots=0).result().values[0])
    expected_idx = sum(((4 >> b) & 1) << (len(out_qs) - 1 - b) for b in range(len(out_qs)))
    assert probs[expected_idx] == pytest.approx(1.0, abs=1e-12)


@pytest.mark.parametrize(
    ("num_operands", "bit_width"),
    [(1, 2), (2, 1), (2, 2), (3, 2), (4, 1), (4, 2)],
)
def test_wallace_multi_operand_adder(ftqc, num_operands, bit_width):
    a_circ, out_qs = ftqc.build_wallace_multi_operand_adder(num_operands, bit_width)
    if (num_operands, bit_width) == (3, 2):
        assert a_circ.qubit_count == 10
        assert sum(1 for ins in a_circ.instructions if ins.operator.name == "CCNot") == 4

    sim = LocalSimulator()
    rng = np.random.default_rng(42 + num_operands * 10 + bit_width)
    test_vectors = [
        [0] * num_operands,
        [(1 << bit_width) - 1] * num_operands,
        list(map(int, rng.integers(0, 1 << bit_width, size=num_operands))),
    ]
    for vals in test_vectors:
        prep = Circuit()
        for k, val in enumerate(vals):
            for b in range(bit_width):
                q = k * bit_width + b
                if (val >> b) & 1:
                    prep.x(q)
                else:
                    prep.i(q)
        full = prep + a_circ
        full.probability(target=out_qs)
        probs = np.asarray(sim.run(full, shots=0).result().values[0])
        expected_sum = sum(vals)
        expected_idx = sum(
            ((expected_sum >> b) & 1) << (len(out_qs) - 1 - b) for b in range(len(out_qs))
        )
        assert probs[expected_idx] == pytest.approx(1.0, abs=1e-12)


def test_wallace_adder_logarithmic_depth_and_subroutines(ftqc):
    # Non-contiguous operand_registers and custom ancilla_start work identically.
    regs = [[1, 4], [7, 9], [11, 13]]
    a_nc, out_nc = ftqc.build_wallace_multi_operand_adder(
        3, 2, operand_registers=regs, ancilla_start=14
    )
    prep = Circuit()
    vals = [3, 2, 3]
    for reg, val in zip(regs, vals, strict=True):
        for b, q in enumerate(reg):
            if (val >> b) & 1:
                prep.x(q)
            else:
                prep.i(q)
    full_nc = prep + a_nc
    full_nc.probability(target=out_nc)
    probs = np.asarray(LocalSimulator().run(full_nc, shots=0).result().values[0])
    expected_idx = sum(((sum(vals) >> b) & 1) << (len(out_nc) - 1 - b) for b in range(len(out_nc)))
    assert probs[expected_idx] == pytest.approx(1.0, abs=1e-12)

    c_16, _ = ftqc.build_wallace_multi_operand_adder(16, 8)
    c_32, _ = ftqc.build_wallace_multi_operand_adder(32, 8)
    # Doubling K from 16 to 32 adds only O(1) Wallace layers, far below sequential K*w scaling.
    assert c_32.depth - c_16.depth < 16

    # Subroutine wrappers return Circuit (never tuple) and attach cleanly on Circuit.
    c_sub = Circuit().shared_address_anf_qrom([1, 2, 3, 0], num_addr_bits=2, bit_widths=2)
    assert isinstance(c_sub, Circuit)

    w_sub = Circuit().wallace_popcount(4)
    assert isinstance(w_sub, Circuit)
    assert sum(1 for ins in w_sub.instructions if ins.operator.name == "CCNot") == 3

    a_sub = Circuit().wallace_multi_operand_adder(3, 2)
    assert isinstance(a_sub, Circuit)
    assert sum(1 for ins in a_sub.instructions if ins.operator.name == "CCNot") == 4


def test_end_to_end_qrom_to_wallace_adder_reusing_ancillas(ftqc):
    tables = [
        [1, 3, 2, 0, 3, 1, 2, 3],
        [2, 1, 3, 2, 0, 3, 1, 2],
        [0, 2, 1, 3, 2, 3, 0, 1],
    ]
    addr = [0, 1, 2]
    target_regs = [[3, 4], [5, 6], [7, 8]]
    qrom_circ = ftqc.build_shared_address_anf_qrom(
        tables,
        num_addr_bits=3,
        bit_widths=2,
        addr_qubits=addr,
        target_registers=target_regs,
        ancilla_start=9,
    )
    add_circ, sum_qs = ftqc.build_wallace_multi_operand_adder(
        3, 2, operand_registers=target_regs, ancilla_start=9
    )

    full = Circuit().h(addr) + qrom_circ + add_circ
    assert full.qubit_count == 13
    full.state_vector()
    sv = np.asarray(LocalSimulator().run(full, shots=0).result().values[0], dtype=complex)
    qubits = [int(q) for q in full.qubits]
    qpos = {q: idx for idx, q in enumerate(qubits)}

    # Sum probability mass across all garbage/workspace bits conditioned on (addr, sum_qs).
    observed_dist = np.zeros((8, 16), dtype=float)
    for i, amp in enumerate(sv):
        prob = float(abs(amp) ** 2)
        if prob > 0:
            m_val = _extract_register_int(i, len(qubits), qpos, addr)
            s_val = _extract_register_int(i, len(qubits), qpos, sum_qs)
            observed_dist[m_val, s_val] += prob

    expected_dist = np.zeros((8, 16), dtype=float)
    for m in range(8):
        expected_sum = sum(tables[k][m] for k in range(3))
        expected_dist[m, expected_sum] = 1.0 / 8.0

    assert float(np.sum(np.abs(observed_dist - expected_dist))) < 1e-11


def test_validation_errors(ftqc):
    with pytest.raises(ValueError):
        ftqc.build_shared_address_anf_qrom([])
    with pytest.raises(ValueError):
        ftqc.build_shared_address_anf_qrom([[1, 2], [3]])
    with pytest.raises(ValueError):
        ftqc.build_shared_address_anf_qrom([1, 2, 3], num_addr_bits=1)
    with pytest.raises(ValueError):
        ftqc.build_shared_address_anf_qrom([1, 8], num_addr_bits=1, bit_widths=3)
    with pytest.raises(ValueError):
        ftqc.build_shared_address_anf_qrom([1, 2, 3, 1], addr_qubits=[0, 1], ancilla_start=1)
    with pytest.raises(ValueError):
        ftqc.build_wallace_popcount(0)
    with pytest.raises(ValueError):
        ftqc.build_wallace_popcount(3, input_qubits=[0, 1, 2], ancilla_start=2)
    with pytest.raises(ValueError):
        ftqc.build_wallace_multi_operand_adder(2, 2, operand_registers=[[0, 1], [1, 2]])
