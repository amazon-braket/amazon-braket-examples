import os
import sys
import unittest
from unittest.mock import MagicMock

sys.path.append(
    os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "..",
            "..",
            "examples",
            "error_mitigation",
            "on_mitiq",
        )
    )
)
sys.path.append(
    os.path.abspath(
        os.path.join(
            os.path.dirname(__file__), "..", "..", "..", "..", "examples", "error_mitigation"
        )
    )
)

import numpy as np
import pytest
from tools.mitigation_tools import (
    SparseReadoutMitigation,
    apply_readout_twirl,
    bit_mul_distribution,
    build_inverse_quasi_distribution,
    get_twirled_readout_dist,
)
from tools.noise_models import qd_readout, qd_readout_2

from braket.aws import AwsDevice, AwsSession
from braket.circuits import Circuit
from braket.circuits.observables import Z
from braket.device_schema import DeviceActionType
from braket.devices import LocalSimulator


@pytest.mark.mitiq
class TestExecutors(unittest.TestCase):
    def test_braket_executors(self):
        from mitiq import Observable, PauliString
        from mitiq_braket_tools import (
            braket_expectation_executor,
            braket_measurement_executor,
        )

        """Test all braket executors"""
        circuit = Circuit().h(0).cnot(0, 1)
        device = LocalSimulator()

        meas_executor = braket_measurement_executor(device, shots=10000, verbatim=False)
        meas_result = meas_executor.evaluate(circuit, observable=Observable(PauliString("ZZ")))
        exp_executor = braket_expectation_executor(device, Z(0) @ Z(1), shots=10000, verbatim=False)
        exp_result = exp_executor.evaluate(circuit)
        assert abs(exp_result[0] - meas_result[0]) < 0.03


def _mock_device(program_set: bool, max_executables: int = 10) -> MagicMock:
    """Mock AwsDevice-like device exposing an aws_session and device properties."""
    device = MagicMock(spec=AwsDevice)
    device.aws_session = MagicMock(spec=AwsSession)
    action = {DeviceActionType.OPENQASM: MagicMock()}
    if program_set:
        action[DeviceActionType.OPENQASM_PROGRAM_SET] = MagicMock(
            maximumExecutables=max_executables
        )
    device.properties.action = action
    return device


@pytest.mark.mitiq
class TestExecutorBatching:
    @pytest.mark.parametrize("program_set", [True, False])
    def test_can_batch_matches_program_set_support(self, program_set):
        from mitiq_braket_tools import (
            braket_expectation_executor,
            braket_measurement_executor,
        )

        device = _mock_device(program_set, max_executables=7)
        meas_executor = braket_measurement_executor(device, shots=100, verbatim=False)
        exp_executor = braket_expectation_executor(device, Z(0) @ Z(1), shots=100, verbatim=False)
        assert meas_executor.can_batch is program_set
        assert exp_executor.can_batch is program_set
        if program_set:
            assert meas_executor._max_batch_size == 7
            assert exp_executor._max_batch_size == 7


@pytest.mark.mitiq
class TestUserAgent:
    @pytest.mark.parametrize("program_set", [True, False])
    @pytest.mark.parametrize("executor_name", ["measurement", "expectation"])
    def test_user_agent_added(self, executor_name, program_set):
        import mitiq
        from mitiq_braket_tools import (
            braket_expectation_executor,
            braket_measurement_executor,
        )

        device = _mock_device(program_set)
        if executor_name == "measurement":
            braket_measurement_executor(device, shots=100, verbatim=False)
        else:
            braket_expectation_executor(device, Z(0), shots=100, verbatim=False)
        device.aws_session.add_braket_user_agent.assert_called_once_with(
            f"mitiq-braket-tools/mitiq-{mitiq.__version__}"
        )


@pytest.mark.mitiq
class TestMeasurement(unittest.TestCase):
    def test_rem_inverse(self):
        device = qd_readout_2
        ref_dist = get_twirled_readout_dist([1, 2, 3], n_twirls=10, shots=10000, device=device)
        validation = get_twirled_readout_dist([1, 2, 3], n_twirls=10, shots=10000, device=device)

        print(ref_dist)
        quasi1, _ = build_inverse_quasi_distribution(ref_dist, second_order=False)
        # quasi2, factors2 = build_inverse_quasi_distribution(ref_dist, second_order=True)
        print("first order correction: ")
        print(quasi1)
        print("Applied to reference distribution: ")
        print(bit_mul_distribution(quasi1, ref_dist, 3))
        print("Applied to validation distribution: ")
        print(bit_mul_distribution(quasi1, validation, 3))
        # print('second order correction')

    def test_sparse_readout(self):

        device = qd_readout
        dist = get_twirled_readout_dist([0, 1], n_twirls=10, shots=100000, device=device)
        sparse = SparseReadoutMitigation(dist)
        circ = Circuit().x(0).x(1)
        circs, paulis = apply_readout_twirl(circ, 5)

        paulis = ["".join(["0" if p in "IZ" else "1" for p in pauli]) for pauli in paulis]
        paulis = np.array(paulis, dtype=object)
        results = []
        for n, c in enumerate(circs):
            res = device.run(c.measure(range(2)), shots=10000).result().measurement_counts
            results.append(res)
            print(
                res,
                paulis[n],
            )
            print(sparse.process_single(res, n, "ZI", paulis))
