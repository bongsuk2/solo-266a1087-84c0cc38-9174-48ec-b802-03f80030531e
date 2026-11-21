"""Calibration solver backed by the native HiGHS LP engine.

Lexicographic optimisation, two linear programmes:

Stage 1 minimises the sum of absolute group deviations
        sum_g |weighted_count_g - target_g| across both dimensions,
        subject to 0.5 * init_weight <= w_i <= 2 * init_weight.

Stage 2 keeps that optimum deviation fixed (gap <= optimum + tolerance) and
        minimises sum_i |w_i - init_weight_i|.

Absolute values are modelled with non-negative slack pairs:
  * group g:  A_g w + d+_g - d-_g = target_g;
  * household i movement:  w_i - v_i <= init_i and -w_i - v_i <= -init_i.

The factor bounds make the feasible region a non-empty compact box, so both
LPs always have an optimum; any non-optimal solver status is reported as a
computation failure instead of returning partial numbers.

Balance determination
---------------------
Inputs are capped at 1,000,000 with at most six decimal places, so the
smallest *meaningful* group deviation is 1e-6.  Balance is decided from the
stage-1 slack variables (``d+ - d-`` per group): when the targets are
reachable HiGHS drives those slacks to exactly zero at every input scale
(single households and ten-thousand-member groups alike), while a genuine
shortfall shows up with its full magnitude -- a 5e-7 gap is reported as
~5e-7, down to the detection floor.  A batch is therefore balanced only when
**every** group of both dimensions has its slack inside
``BALANCE_ABS_EPS`` (2e-7, five times below the 1e-6 input quantum).  Stage
2 only picks the minimum-movement weights among the stage-1 optima; its
larger floating-point noise at million-scale variables never feeds the
balance decision.

When the batch cannot be balanced, no weights are served.  The group
differences are then aggregated household-by-household from the best
feasible solution actually returned, so the numbers always reconcile with
the (withheld) per-household weights.
"""

from __future__ import annotations

import math
import os
from contextlib import contextmanager
from dataclasses import dataclass

import highspy
import numpy as np

LOWER_FACTOR = 0.5
UPPER_FACTOR = 2.0
# Extra slack (in household units) allowed when freezing the stage-1 optimum.
# Kept far below the 1e-6 input granularity so a truly balanceable batch can
# never be misreported as unbalanced by the freeze constraint.
GAP_TOLERANCE = 1e-8
# HiGHS feasibility/optimality tolerances: tighter than the default 1e-7 so
# that six-decimal-place targets are honoured well below the 1e-6 gap that
# distinguishes a real imbalance from numerical noise.
SOLVER_TOLERANCE = 1e-9
# Per-group balance band applied to the stage-1 slacks.  Empirically the
# slacks are exactly zero for reachable targets at all supported scales, so
# this only guards against residual solver noise; it stays well under 1e-6.
BALANCE_ABS_EPS = 2e-7


@contextmanager
def _silence_stdout():
    """Redirect the OS-level stdout (the HiGHS banner is emitted by native
    code during Highs() construction, before any Python option takes effect).
    """
    devnull = os.open(os.devnull, os.O_WRONLY)
    saved = os.dup(1)
    try:
        os.dup2(devnull, 1)
        yield
    finally:
        os.dup2(saved, 1)
        os.close(devnull)
        os.close(saved)


@dataclass
class Group:
    dimension: str
    name: str
    target: float


@dataclass
class SolveResult:
    weights: list[float]
    balanced: bool
    gap: float
    group_diffs: list[dict]
    failure_reason: str | None = None


def _new_highs() -> highspy.Highs:
    with _silence_stdout():
        h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("log_to_console", False)
    # Both LPs are small in row count; simplex handles the bounds-heavy form.
    h.setOptionValue("solver", "simplex")
    # Tight feasibility tolerances are required for six-decimal targets:
    # the default 1e-7 would let residuals approach the 1e-6 input quantum.
    for option in (
        "primal_feasibility_tolerance",
        "dual_feasibility_tolerance",
        "primal_residual_tolerance",
        "dual_residual_tolerance",
    ):
        h.setOptionValue(option, SOLVER_TOLERANCE)
    return h


def _group_row(members: np.ndarray, slack_plus: int, slack_minus: int):
    """Indices/values for sum(member weights) - d+ + d- = target.

    With that convention d+ - d- = weighted_count - target, i.e. the
    reported difference.  Both slacks are non-negative and the objective
    minimises their sum, so at optimum one of each pair is zero.
    """
    idx = np.concatenate(
        [members.astype(np.int32), np.array([slack_plus, slack_minus], np.int32)]
    )
    val = np.concatenate(
        [np.ones(len(members)), np.array([-1.0, 1.0])]
    )
    return idx, val


def _check_status(h: highspy.Highs, stage: str) -> str | None:
    status = h.getModelStatus()
    if status == highspy.HighsModelStatus.kOptimal:
        return None
    return f"{stage}线性规划未取得最优解: {h.modelStatusToString(status)}"


def solve(households: list[dict], target_rows: list[dict]) -> SolveResult:
    n = len(households)
    init = np.array([h["init_weight"] for h in households], dtype=float)
    lower = LOWER_FACTOR * init
    upper = UPPER_FACTOR * init

    groups = [Group(d, g, float(t)) for d, g, t in target_rows]
    m = len(groups)
    targets = np.array([g.target for g in groups], dtype=float)

    membership: list[np.ndarray] = []
    for group in groups:
        members = [
            i for i, hh in enumerate(households)
            if hh[group.dimension] == group.name
        ]
        membership.append(np.asarray(members, dtype=np.int32))

    # ------------------------------------------------------------------
    # Stage 1: variables [w (n), d+ (m), d- (m)], min sum(d+ + d-)
    # equality per group: sum_{i in g} w_i + d+_g - d-_g = target_g
    # ------------------------------------------------------------------
    h1 = _new_highs()
    h1.addVars(
        n + 2 * m,
        np.concatenate([lower, np.zeros(2 * m)]),
        np.concatenate([upper, np.full(2 * m, highspy.kHighsInf)]),
    )
    h1.changeColsCost(
        2 * m,
        np.arange(n, n + 2 * m, dtype=np.int32),
        np.ones(2 * m),
    )
    for gi, members in enumerate(membership):
        idx, val = _group_row(members, n + gi, n + m + gi)
        t = float(targets[gi])
        h1.addRow(t, t, len(idx), idx, val)

    h1.run()
    reason = _check_status(h1, "第一阶段")
    if reason is not None:
        return SolveResult([], False, math.inf, [], failure_reason=reason)

    stage1_solution = np.asarray(h1.getSolution().col_value, dtype=float)
    d_plus_1 = stage1_solution[n:n + m]
    d_minus_1 = stage1_solution[n + m:n + 2 * m]
    # Authoritative per-group deviations from the stage-1 optimum slacks.
    stage1_diffs = d_plus_1 - d_minus_1
    opt_gap = float(np.abs(stage1_diffs).sum())

    # Balanced only when EVERY group of both dimensions hits its target.
    # The stage-1 slacks are exactly zero for reachable targets at any
    # supported input scale; anything above the noise band is a real gap.
    balanced = bool(np.all(np.abs(stage1_diffs) <= BALANCE_ABS_EPS))

    # ------------------------------------------------------------------
    # Stage 2: variables [w (n), v (n), d+ (m), d- (m)], min sum(v)
    # group equalities as stage 1 (slack columns start at 2n)
    # movement: w - v <= init ;  -w - v <= -init
    # freeze:   sum(d+ + d-) <= opt_gap + GAP_TOLERANCE
    # ------------------------------------------------------------------
    h2 = _new_highs()
    h2.addVars(
        2 * n + 2 * m,
        np.concatenate([lower, np.zeros(n + 2 * m)]),
        np.concatenate([upper, np.full(n + 2 * m, highspy.kHighsInf)]),
    )
    h2.changeColsCost(
        n, np.arange(n, 2 * n, dtype=np.int32), np.ones(n)
    )
    for gi, members in enumerate(membership):
        idx, val = _group_row(members, 2 * n + gi, 2 * n + m + gi)
        t = float(targets[gi])
        h2.addRow(t, t, len(idx), idx, val)

    for i in range(n):
        pair = np.array([i, n + i], dtype=np.int32)
        h2.addRow(
            -highspy.kHighsInf, float(init[i]), 2, pair,
            np.array([1.0, -1.0]),
        )
        h2.addRow(
            -highspy.kHighsInf, float(-init[i]), 2, pair,
            np.array([-1.0, -1.0]),
        )

    h2.addRow(
        -highspy.kHighsInf,
        opt_gap + GAP_TOLERANCE,
        2 * m,
        np.arange(2 * n, 2 * n + 2 * m, dtype=np.int32),
        np.ones(2 * m),
    )

    h2.run()
    reason = _check_status(h2, "第二阶段")
    if reason is not None:
        return SolveResult([], False, opt_gap, [], failure_reason=reason)

    solution = np.asarray(h2.getSolution().col_value, dtype=float)
    weights = solution[:n]

    # Clamp tiny numerical drift outside the legal factor range.
    weights = np.minimum(np.maximum(weights, lower), upper)

    # Reported differences are aggregated directly from the per-household
    # weights of this optimal solution (difference = weighted_count - target
    # per group), so served numbers always reconcile household-by-household
    # with the run's best feasible weights.
    group_diffs: list[dict] = []
    per_group_residuals: list[float] = []
    for gi, group in enumerate(groups):
        member_weights = [float(weights[i]) for i in membership[gi]]
        weighted = math.fsum(member_weights)
        diff = weighted - float(targets[gi])
        per_group_residuals.append(abs(diff))
        group_diffs.append(
            {
                "dimension": group.dimension,
                "group_name": group.name,
                "weighted_count": weighted,
                "target_count": float(targets[gi]),
                "difference": diff,
            }
        )

    gap = math.fsum(per_group_residuals)

    return SolveResult(
        weights=[float(w) for w in weights],
        balanced=balanced,
        gap=gap,
        group_diffs=group_diffs,
    )
