"""CiA 402 state machine, vectorised over axes (ARCHITECTURE.md section 6.3)."""

from __future__ import annotations

from enum import Enum, IntEnum
from typing import Any

import numpy as np
from numpy.typing import NDArray

Words = NDArray[np.uint16]
States = NDArray[np.uint8]


class DriveState(IntEnum):
    NOT_READY = 0
    SWITCH_ON_DISABLED = 1
    READY_TO_SWITCH_ON = 2
    SWITCHED_ON = 3
    OPERATION_ENABLED = 4
    QUICK_STOP_ACTIVE = 5
    FAULT_REACTION = 6
    FAULT = 7


class Goal(Enum):
    """Where the master wants every drive to be. No goal ever resets a fault."""

    DISABLED = "disabled"
    ENABLED = "enabled"
    QUICK_STOP = "quick_stop"


CW_DISABLE_VOLTAGE = 0x0000
CW_QUICK_STOP = 0x0002
CW_SHUTDOWN = 0x0006
CW_SWITCH_ON = 0x0007
CW_ENABLE_OPERATION = 0x000F
CW_FAULT_RESET = 0x0080

SW_WARNING = 1 << 7
SW_FOLLOWING_ERROR = 1 << 13  # in CSP mode

_STATE_BITS = {  # value of (statusword & 0x6F) for the states that use bit 5
    0x21: DriveState.READY_TO_SWITCH_ON,
    0x23: DriveState.SWITCHED_ON,
    0x27: DriveState.OPERATION_ENABLED,
    0x07: DriveState.QUICK_STOP_ACTIVE,
}
_STATE_BITS_4F = {
    0x00: DriveState.NOT_READY,
    0x40: DriveState.SWITCH_ON_DISABLED,
    0x0F: DriveState.FAULT_REACTION,
    0x08: DriveState.FAULT,
}


def _state_table() -> States:
    # A bit pattern outside the standard counts as not ready, never as enabled.
    return np.array(
        [_STATE_BITS.get(i & 0x6F, _STATE_BITS_4F.get(i & 0x4F, 0)) for i in range(0x80)],
        dtype=np.uint8,
    )


_DECODE = _state_table()

_COMMANDS = {
    Goal.DISABLED: {},
    Goal.ENABLED: {
        DriveState.SWITCH_ON_DISABLED: CW_SHUTDOWN,
        DriveState.READY_TO_SWITCH_ON: CW_SWITCH_ON,
        DriveState.SWITCHED_ON: CW_ENABLE_OPERATION,
        DriveState.OPERATION_ENABLED: CW_ENABLE_OPERATION,
    },
    Goal.QUICK_STOP: {
        DriveState.OPERATION_ENABLED: CW_QUICK_STOP,
        DriveState.QUICK_STOP_ACTIVE: CW_QUICK_STOP,
    },
}
_CONTROLWORDS = {
    goal: np.array([commands.get(s, CW_DISABLE_VOLTAGE) for s in DriveState], dtype=np.uint16)
    for goal, commands in _COMMANDS.items()
}


def decode_statusword(statusword: NDArray[Any]) -> States:
    return np.asarray(_DECODE[statusword & 0x6F])


def controlwords(state: States, goal: Goal, reset_faults: bool = False) -> Words:
    """The next controlword for each axis.

    A faulted axis gets 0 unless ``reset_faults`` is set, so setting it always
    makes the rising edge on bit 7 that a reset needs.
    """
    words = _CONTROLWORDS[goal][state]
    if reset_faults:
        words[state == DriveState.FAULT] = CW_FAULT_RESET
    return words


# --- Drive side, for simulators --------------------------------------------

_STATUSWORDS = np.array(
    [0x0200, 0x0240, 0x0231, 0x0233, 0x1237, 0x0217, 0x021F, 0x0218], dtype=np.uint16
)


def encode_statusword(state: States) -> Words:
    return _STATUSWORDS[state]


def drive_transition(
    state: States, controlword: Words, previous: Words, resettable: NDArray[np.bool_]
) -> States:
    """One step of a drive's own state machine, as CiA 402 transitions 2 to 15."""
    cw = controlword
    s = DriveState
    new = state.copy()
    off, ready, on, enabled = (
        state == s.SWITCH_ON_DISABLED,
        state == s.READY_TO_SWITCH_ON,
        state == s.SWITCHED_ON,
        state == s.OPERATION_ENABLED,
    )
    powered = ready | on | enabled
    new[(off | on | enabled) & ((cw & 0x87) == 0x06)] = s.READY_TO_SWITCH_ON
    new[(ready | enabled) & ((cw & 0x8F) == 0x07)] = s.SWITCHED_ON
    new[on & ((cw & 0x8F) == 0x0F)] = s.OPERATION_ENABLED
    quick = (cw & 0x86) == 0x02
    new[(ready | on) & quick] = s.SWITCH_ON_DISABLED
    new[enabled & quick] = s.QUICK_STOP_ACTIVE
    new[(powered | (state == s.QUICK_STOP_ACTIVE)) & ((cw & 0x82) == 0)] = s.SWITCH_ON_DISABLED
    edge = ((cw & CW_FAULT_RESET) != 0) & ((previous & CW_FAULT_RESET) == 0)
    new[(state == s.FAULT) & edge & resettable] = s.SWITCH_ON_DISABLED
    return new
