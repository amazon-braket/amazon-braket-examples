"""Fault-tolerant quantum arithmetic and shared-address QROM builders for Amazon Braket.

Provides clean-ancilla Algebraic Normal Form (ANF) shared-address QROM circuits and
logarithmic-depth Wallace carry-save tree circuits (popcount and multi-operand addition)
built with native ``braket.circuits.Circuit`` instructions and registered subroutines.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence

import numpy as np

from braket.circuits import Circuit, circuit


def _as_int(value: int | np.integer, name: str) -> int:
    """Convert an integer-like value (excluding bool) to a Python int."""
    if isinstance(value, bool) or not isinstance(value, int | np.integer):
        raise TypeError(f"{name} must be an integer, got {type(value).__name__}")
    return int(value)


def _validate_disjoint_qubits(registers: Sequence[Sequence[int]], label: str) -> set[int]:
    """Validate that all qubit indices across registers are non-negative and mutually disjoint."""
    used: set[int] = set()
    for reg in registers:
        for q in reg:
            if q < 0:
                raise ValueError(f"{label} qubit indices must be non-negative, got {q}")
            if q in used:
                raise ValueError(f"Duplicate qubit index {q} in {label}")
            used.add(q)
    return used


def _normalize_tables(
    tables: Sequence[int] | Sequence[Sequence[int]],
) -> list[list[int]]:
    """Normalize a 1D lookup table or 2D sequence of K parallel lookup tables."""
    if len(tables) == 0:
        raise ValueError("tables must be non-empty")

    first = tables[0]
    if isinstance(first, bool):
        raise TypeError("tables entries must be integers, not bool")
    if isinstance(first, int | np.integer):
        raw_tables: list[Sequence[int]] = [tables]  # type: ignore[list-item]
    elif isinstance(first, Sequence | np.ndarray) and not isinstance(first, str | bytes):
        raw_tables = list(tables)  # type: ignore[arg-type]
    else:
        raise TypeError(
            "tables must be a 1D sequence of ints or a 2D sequence of sequences of ints"
        )

    num_rows = len(raw_tables[0])
    if num_rows == 0:
        raise ValueError("Each lookup table must contain at least one entry")

    norm_tables: list[list[int]] = []
    for k, tbl in enumerate(raw_tables):
        if len(tbl) != num_rows:
            raise ValueError(
                f"All parallel tables must have the same number of rows; "
                f"table 0 has {num_rows}, table {k} has {len(tbl)}"
            )
        row: list[int] = []
        for idx, val in enumerate(tbl):
            iv = _as_int(val, f"tables[{k}][{idx}]")
            if iv < 0:
                raise ValueError(f"Table entry tables[{k}][{idx}] must be non-negative, got {iv}")
            row.append(iv)
        norm_tables.append(row)
    return norm_tables


def _resolve_bit_widths(
    norm_tables: list[list[int]],
    bit_widths: int | Sequence[int] | None,
    target_registers: Sequence[int] | Sequence[Sequence[int]] | None,
) -> tuple[list[int], list[list[int]] | None]:
    """Resolve per-table bit widths and validate optional target registers."""
    num_tables = len(norm_tables)
    parsed_targets: list[list[int]] | None = None

    if target_registers is not None:
        if len(target_registers) == 0:
            raise ValueError("target_registers must be non-empty when provided")
        first_t = target_registers[0]
        if isinstance(first_t, int | np.integer) and not isinstance(first_t, bool):
            if num_tables != 1:
                raise ValueError("Flat target_registers is only valid for a single table (K=1)")
            parsed_targets = [[_as_int(q, "target_registers") for q in target_registers]]  # type: ignore[arg-type]
        else:
            if len(target_registers) != num_tables:
                raise ValueError(
                    f"Expected {num_tables} target registers, got {len(target_registers)}"
                )
            parsed_targets = [
                [_as_int(q, f"target_registers[{k}]") for q in reg]  # type: ignore[union-attr]
                for k, reg in enumerate(target_registers)
            ]

    if bit_widths is None:
        if parsed_targets is not None:
            widths = [len(reg) for reg in parsed_targets]
        else:
            widths = [max(1, max(tbl).bit_length()) for tbl in norm_tables]
    elif isinstance(bit_widths, int | np.integer) and not isinstance(bit_widths, bool):
        widths = [int(bit_widths)] * num_tables
    elif isinstance(bit_widths, Sequence | np.ndarray) and not isinstance(bit_widths, str | bytes):
        if len(bit_widths) != num_tables:
            raise ValueError(f"Expected {num_tables} entries in bit_widths, got {len(bit_widths)}")
        widths = [_as_int(w, f"bit_widths[{k}]") for k, w in enumerate(bit_widths)]
    else:
        raise TypeError("bit_widths must be an int, a sequence of ints, or None")

    for k, w in enumerate(widths):
        if w < 1:
            raise ValueError(f"bit_widths[{k}] must be >= 1, got {w}")
        limit = 1 << w
        max_val = max(norm_tables[k])
        if max_val >= limit:
            raise ValueError(
                f"Table {k} contains value {max_val} which exceeds {w}-bit capacity (< {limit})"
            )
        if parsed_targets is not None and len(parsed_targets[k]) != w:
            raise ValueError(
                f"target_registers[{k}] has length {len(parsed_targets[k])}, expected {w}"
            )

    return widths, parsed_targets


def _mobius_anf(truth_table: list[int], num_bits: int) -> list[int]:
    """Compute exact GF(2) Mobius transform (Algebraic Normal Form coefficients)."""
    anf = list(truth_table)
    for bit in range(num_bits):
        step = 1 << bit
        for mask in range(1 << num_bits):
            if mask & step:
                anf[mask] ^= anf[mask ^ step]
    return anf


def _close_subset_masks(raw_masks: set[int]) -> list[int]:
    """Ensure every subset mask of weight >= 3 has a parent chain down to weight 2."""
    needed = set(raw_masks)
    for mask in sorted(raw_masks, key=lambda m: -m.bit_count()):
        curr = mask
        while curr.bit_count() >= 3:
            found_existing = False
            for bit in range(curr.bit_length()):
                if (curr >> bit) & 1:
                    sub = curr ^ (1 << bit)
                    if sub in needed:
                        found_existing = True
                        break
            if found_existing:
                break
            parent = curr ^ (curr & -curr)
            needed.add(parent)
            curr = parent
    return sorted(needed, key=lambda m: (m.bit_count(), m))


def _emit_subset_ancillas(
    circ: Circuit,
    half_qubits: Sequence[int],
    subset_masks: list[int],
    anc_map: dict[int, int],
) -> list[tuple[int, int, int]]:
    """Compute nonlinear subset monomials in increasing weight and record CCNot steps."""
    steps: list[tuple[int, int, int]] = []
    for mask in subset_masks:
        target = anc_map[mask]
        if mask.bit_count() == 2:
            lsb = mask & -mask
            b0 = lsb.bit_length() - 1
            b1 = (mask ^ lsb).bit_length() - 1
            ctrl1, ctrl2 = half_qubits[b0], half_qubits[b1]
        else:
            ctrl1 = -1
            ctrl2 = -1
            for bit in range(mask.bit_length()):
                if (mask >> bit) & 1:
                    sub = mask ^ (1 << bit)
                    if sub in anc_map:
                        ctrl1, ctrl2 = anc_map[sub], half_qubits[bit]
                        break
            if ctrl1 < 0:
                raise RuntimeError(f"Missing parent subset for mask {bin(mask)}")
        circ.ccnot(ctrl1, ctrl2, target)
        steps.append((ctrl1, ctrl2, target))
    return steps


def build_shared_address_anf_qrom(
    tables: Sequence[int] | Sequence[Sequence[int]],
    num_addr_bits: int | None = None,
    bit_widths: int | Sequence[int] | None = None,
    addr_qubits: Sequence[int] | None = None,
    target_registers: Sequence[int] | Sequence[Sequence[int]] | None = None,
    ancilla_start: int | None = None,
    uncompute_ancillas: bool = True,
) -> Circuit:
    """Build a clean-ancilla GF(2) ANF shared-address QROM circuit for 1D or K parallel tables.

    Splits the ``n`` address bits into halves ``n_lo = n // 2`` and ``n_hi = n - n_lo``,
    precomputes only the needed nonlinear subset monomials in each half, streams active
    cross-monomials onto one recycled ancilla ``p_anc`` (uncomputing ``p_anc`` right after
    CNOT fanout across all ``K`` parallel target registers), and optionally uncomputes all
    subset ancillas back to ``|0>`` so zero ancillas leak.

    Args:
        tables: Single 1D lookup table (length ``M``) or 2D sequence of ``K`` parallel
            tables each of length ``M`` (``1 <= M <= 2**n``).
        num_addr_bits: Address register width ``n >= 1``. Inferred from ``addr_qubits`` or
            ``max(1, (M - 1).bit_length())`` when ``None``.
        bit_widths: Uniform bit width or per-table sequence of bit widths. Inferred from
            ``target_registers`` or maximum table values when ``None``.
        addr_qubits: Optional explicit address qubit indices (LSB first).
        target_registers: Optional explicit target qubit registers (LSB first per table).
        ancilla_start: Optional starting index for contiguous workspace ancilla qubits.
        uncompute_ancillas: If ``True`` (default), uncompute all subset ancillas back to
            ``|0>`` at the end of the circuit.

    Returns:
        A native ``braket.circuits.Circuit`` applying ``|m>|y>|0> -> |m>|y ^ T[m]>|0>``.
    """
    norm_tables = _normalize_tables(tables)
    num_rows = len(norm_tables[0])
    widths, parsed_targets = _resolve_bit_widths(norm_tables, bit_widths, target_registers)

    if addr_qubits is not None:
        resolved_addr = [_as_int(q, "addr_qubits") for q in addr_qubits]
        if num_addr_bits is None:
            num_addr_bits = len(resolved_addr)
        elif len(resolved_addr) != num_addr_bits:
            raise ValueError(
                f"addr_qubits has length {len(resolved_addr)}, expected {num_addr_bits}"
            )
    else:
        if num_addr_bits is None:
            num_addr_bits = max(1, (num_rows - 1).bit_length())
        resolved_addr = list(range(num_addr_bits))

    n = _as_int(num_addr_bits, "num_addr_bits")
    if n < 1:
        raise ValueError(f"num_addr_bits must be >= 1, got {n}")
    if num_rows > (1 << n):
        raise ValueError(f"Table has {num_rows} rows, exceeding 2**{n} = {1 << n}")

    if parsed_targets is None:
        next_q = max(resolved_addr) + 1
        resolved_targets: list[list[int]] = []
        for w in widths:
            resolved_targets.append(list(range(next_q, next_q + w)))
            next_q += w
    else:
        resolved_targets = parsed_targets

    used_qubits = _validate_disjoint_qubits([resolved_addr, *resolved_targets], "QROM")

    # Compute GF(2) ANF coefficients per target qubit across all K parallel tables.
    anf_by_monomial: dict[int, list[int]] = {}
    table_size = 1 << n
    for k, tbl in enumerate(norm_tables):
        for bpos in range(widths[k]):
            out_q = resolved_targets[k][bpos]
            truth = [((tbl[m] >> bpos) & 1) if m < num_rows else 0 for m in range(table_size)]
            coeffs = _mobius_anf(truth, n)
            for mask, coeff in enumerate(coeffs):
                if coeff:
                    anf_by_monomial.setdefault(mask, []).append(out_q)

    n_lo = n // 2
    lo_mask_all = (1 << n_lo) - 1
    raw_lo: set[int] = set()
    raw_hi: set[int] = set()
    cross_terms: list[tuple[int, int, list[int]]] = []

    for mask, targets in sorted(anf_by_monomial.items()):
        lo_m = mask & lo_mask_all
        hi_m = mask >> n_lo
        if lo_m.bit_count() >= 2:
            raw_lo.add(lo_m)
        if hi_m.bit_count() >= 2:
            raw_hi.add(hi_m)
        if lo_m > 0 and hi_m > 0:
            cross_terms.append((lo_m, hi_m, targets))

    needed_lo = _close_subset_masks(raw_lo)
    needed_hi = _close_subset_masks(raw_hi)
    num_ancillas = len(needed_lo) + len(needed_hi) + (1 if cross_terms else 0)

    start_anc = (
        max(used_qubits) + 1 if ancilla_start is None else _as_int(ancilla_start, "ancilla_start")
    )
    if start_anc < 0:
        raise ValueError(f"ancilla_start must be non-negative, got {start_anc}")
    anc_qubits = list(range(start_anc, start_anc + num_ancillas))
    if set(anc_qubits) & used_qubits:
        raise ValueError(
            f"Workspace ancillas {anc_qubits} collide with address/target qubits {sorted(used_qubits)}"
        )

    lo_anc = {mask: anc_qubits[i] for i, mask in enumerate(needed_lo)}
    hi_anc = {mask: anc_qubits[len(needed_lo) + i] for i, mask in enumerate(needed_hi)}
    p_anc = anc_qubits[-1] if cross_terms else -1

    circ = Circuit()

    # 1. Constant and degree-1 linear terms require no ancillas.
    if 0 in anf_by_monomial:
        for out_q in anf_by_monomial[0]:
            circ.x(out_q)
    for bit in range(n):
        mask = 1 << bit
        if mask in anf_by_monomial:
            ctrl = resolved_addr[bit]
            for out_q in anf_by_monomial[mask]:
                circ.cnot(ctrl, out_q)

    # 2. Compute needed nonlinear low/high half subsets and emit pure-half fanouts.
    lo_steps = _emit_subset_ancillas(circ, resolved_addr[:n_lo], needed_lo, lo_anc)
    for lo_m in needed_lo:
        if lo_m in anf_by_monomial:
            ctrl = lo_anc[lo_m]
            for out_q in anf_by_monomial[lo_m]:
                circ.cnot(ctrl, out_q)

    hi_steps = _emit_subset_ancillas(circ, resolved_addr[n_lo:], needed_hi, hi_anc)
    for hi_m in needed_hi:
        mask = hi_m << n_lo
        if mask in anf_by_monomial:
            ctrl = hi_anc[hi_m]
            for out_q in anf_by_monomial[mask]:
                circ.cnot(ctrl, out_q)

    # 3. Stream cross-monomials onto one recycled ancilla p_anc (computed & uncomputed per term).
    for lo_m, hi_m, targets in cross_terms:
        q_lo = resolved_addr[lo_m.bit_length() - 1] if lo_m.bit_count() == 1 else lo_anc[lo_m]
        q_hi = (
            resolved_addr[n_lo + hi_m.bit_length() - 1] if hi_m.bit_count() == 1 else hi_anc[hi_m]
        )
        circ.ccnot(q_lo, q_hi, p_anc)
        for out_q in targets:
            circ.cnot(p_anc, out_q)
        circ.ccnot(q_lo, q_hi, p_anc)

    # 4. Uncompute subset ancillas back to |0> so 0 ancillas leak.
    if uncompute_ancillas:
        for ctrl1, ctrl2, tgt in reversed(hi_steps):
            circ.ccnot(ctrl1, ctrl2, tgt)
        for ctrl1, ctrl2, tgt in reversed(lo_steps):
            circ.ccnot(ctrl1, ctrl2, tgt)

    return circ


def _apply_full_adder(circ: Circuit, a: int, b: int, cin: int, carry_out: int) -> None:
    """Apply an in-place 1-CCNot carry-save full adder (sum -> b, carry -> carry_out)."""
    circ.cnot(cin, a).cnot(cin, b).ccnot(a, b, carry_out).cnot(cin, carry_out).cnot(a, b).cnot(
        cin, b
    )


def _apply_half_adder(circ: Circuit, a: int, b: int, carry_out: int) -> None:
    """Apply an in-place 1-CCNot half adder (sum -> b, carry -> carry_out)."""
    circ.ccnot(a, b, carry_out).cnot(a, b)


def _reduce_wallace_buckets(
    buckets: list[deque[int]],
    used_qubits: set[int],
    ancilla_start: int | None,
) -> tuple[Circuit, list[int]]:
    """Reduce bit-weight buckets to one output qubit per bit via a Wallace carry-save tree."""
    circ = Circuit()
    next_anc = (
        max(used_qubits) + 1 if ancilla_start is None else _as_int(ancilla_start, "ancilla_start")
    )
    if next_anc < 0:
        raise ValueError(f"ancilla_start must be non-negative, got {next_anc}")

    def alloc_carry() -> int:
        nonlocal next_anc
        cq = next_anc
        next_anc += 1
        if cq in used_qubits:
            raise ValueError(f"Carry ancilla qubit {cq} collides with existing qubit {cq}")
        used_qubits.add(cq)
        return cq

    def step_full_adder(src: deque[int], dst_sum: deque[int], dst_carry: deque[int]) -> None:
        a = src.popleft()
        b = src.popleft()
        cin = src.popleft()
        cq = alloc_carry()
        _apply_full_adder(circ, a, b, cin, cq)
        dst_sum.append(b)
        dst_carry.append(cq)

    out_w = len(buckets)

    # Phase 1: parallel 3:2 carry-save rounds until every column has height <= 2 (O(log K) layers).
    while any(len(col) >= 3 for col in buckets):
        next_buckets: list[deque[int]] = [deque() for _ in range(out_w)]
        for lvl in range(out_w):
            while len(buckets[lvl]) >= 3:
                step_full_adder(buckets[lvl], next_buckets[lvl], next_buckets[lvl + 1])
            next_buckets[lvl].extend(buckets[lvl])
        buckets = next_buckets

    # Phase 2: final carry-propagate sweep across columns of height <= 2 (O(w) depth).
    for lvl in range(out_w):
        while len(buckets[lvl]) >= 3:
            step_full_adder(buckets[lvl], buckets[lvl], buckets[lvl + 1])
        if len(buckets[lvl]) == 2:
            a = buckets[lvl].popleft()
            b = buckets[lvl].popleft()
            cq = alloc_carry()
            _apply_half_adder(circ, a, b, cq)
            buckets[lvl].append(b)
            buckets[lvl + 1].append(cq)

    output_qubits = [buckets[lvl][0] for lvl in range(out_w)]
    return circ, output_qubits


def build_wallace_popcount(
    num_inputs: int,
    *,
    input_qubits: Sequence[int] | None = None,
    ancilla_start: int | None = None,
) -> tuple[Circuit, list[int]]:
    """Build an exact ``num_inputs - popcount(num_inputs)`` CCNot Wallace popcount tree.

    Args:
        num_inputs: Number of input bit qubits (``>= 1``).
        input_qubits: Optional explicit list of ``num_inputs`` input qubit indices.
        ancilla_start: Optional starting index for carry ancilla qubits.

    Returns:
        Tuple ``(circuit, output_qubits)`` with ``output_qubits`` ordered LSB first.
    """
    n = _as_int(num_inputs, "num_inputs")
    if n < 1:
        raise ValueError(f"num_inputs must be >= 1, got {n}")

    if input_qubits is None:
        inputs = list(range(n))
    else:
        inputs = [_as_int(q, "input_qubits") for q in input_qubits]
        if len(inputs) != n:
            raise ValueError(f"Expected {n} input_qubits, got {len(inputs)}")

    used_qubits = _validate_disjoint_qubits([inputs], "input_qubits")
    out_w = n.bit_length()
    buckets: list[deque[int]] = [deque() for _ in range(out_w)]
    buckets[0].extend(inputs)
    return _reduce_wallace_buckets(buckets, used_qubits, ancilla_start)


def build_wallace_multi_operand_adder(
    num_operands: int,
    bit_width: int,
    *,
    operand_registers: Sequence[Sequence[int]] | None = None,
    ancilla_start: int | None = None,
) -> tuple[Circuit, list[int]]:
    """Build an ``O(log K + w)``-depth Wallace carry-save multi-operand adder with zero SWAPs.

    Args:
        num_operands: Number of ``bit_width``-bit unsigned operands ``K >= 1``.
        bit_width: Bit width ``w >= 1`` of each operand register.
        operand_registers: Optional explicit sequence of ``K`` length-``w`` qubit registers
            (each ordered LSB first).
        ancilla_start: Optional starting index for carry ancilla qubits.

    Returns:
        Tuple ``(circuit, output_qubits)`` with ``output_qubits`` ordered LSB first.
    """
    k_ops = _as_int(num_operands, "num_operands")
    w = _as_int(bit_width, "bit_width")
    if k_ops < 1:
        raise ValueError(f"num_operands must be >= 1, got {k_ops}")
    if w < 1:
        raise ValueError(f"bit_width must be >= 1, got {w}")

    if operand_registers is None:
        regs = [list(range(k * w, (k + 1) * w)) for k in range(k_ops)]
    else:
        if len(operand_registers) != k_ops:
            raise ValueError(f"Expected {k_ops} operand_registers, got {len(operand_registers)}")
        regs = [
            [_as_int(q, f"operand_registers[{k}]") for q in reg]
            for k, reg in enumerate(operand_registers)
        ]
        for k, reg in enumerate(regs):
            if len(reg) != w:
                raise ValueError(f"operand_registers[{k}] has length {len(reg)}, expected {w}")

    used_qubits = _validate_disjoint_qubits(regs, "operand_registers")
    max_sum = k_ops * ((1 << w) - 1)
    out_w = max(1, max_sum.bit_length())
    buckets: list[deque[int]] = [deque() for _ in range(out_w)]
    for bpos in range(w):
        for reg in regs:
            buckets[bpos].append(reg[bpos])
    return _reduce_wallace_buckets(buckets, used_qubits, ancilla_start)


@circuit.subroutine(register=True)
def shared_address_anf_qrom(
    tables: Sequence[int] | Sequence[Sequence[int]],
    num_addr_bits: int | None = None,
    bit_widths: int | Sequence[int] | None = None,
    addr_qubits: Sequence[int] | None = None,
    target_registers: Sequence[int] | Sequence[Sequence[int]] | None = None,
    ancilla_start: int | None = None,
    uncompute_ancillas: bool = True,
) -> Circuit:
    """Circuit subroutine wrapper for :func:`build_shared_address_anf_qrom`."""
    return build_shared_address_anf_qrom(
        tables,
        num_addr_bits=num_addr_bits,
        bit_widths=bit_widths,
        addr_qubits=addr_qubits,
        target_registers=target_registers,
        ancilla_start=ancilla_start,
        uncompute_ancillas=uncompute_ancillas,
    )


@circuit.subroutine(register=True)
def wallace_popcount(
    num_inputs: int,
    *,
    input_qubits: Sequence[int] | None = None,
    ancilla_start: int | None = None,
) -> Circuit:
    """Circuit subroutine wrapper for :func:`build_wallace_popcount`."""
    circ, _ = build_wallace_popcount(
        num_inputs,
        input_qubits=input_qubits,
        ancilla_start=ancilla_start,
    )
    return circ


@circuit.subroutine(register=True)
def wallace_multi_operand_adder(
    num_operands: int,
    bit_width: int,
    *,
    operand_registers: Sequence[Sequence[int]] | None = None,
    ancilla_start: int | None = None,
) -> Circuit:
    """Circuit subroutine wrapper for :func:`build_wallace_multi_operand_adder`."""
    circ, _ = build_wallace_multi_operand_adder(
        num_operands,
        bit_width,
        operand_registers=operand_registers,
        ancilla_start=ancilla_start,
    )
    return circ
