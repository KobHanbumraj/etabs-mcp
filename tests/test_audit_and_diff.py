"""Unit tests for audit_model and preview_model_changes (no ETABS needed)."""

from __future__ import annotations

from etabs_mcp.tools.audit import (
    ImportedFrameRecord,
    IncomingFrame,
    _audit_data,
    _preview_frame_diff,
)


def test_audit_data_flags_all_expected_issues():
    frames = [
        # Column at base (missing restraint at p1)
        {"name": "C1", "section": "C200", "story": "1F", "point_i": "p1", "point_j": "p2", "xi": 0, "yi": 0, "zi": 0, "xj": 0, "yj": 0, "zj": 3},
        # Very close duplicate column at 0.35 m with missing section
        {"name": "C2", "section": "", "story": "1F", "point_i": "p3", "point_j": "p4", "xi": 0.35, "yi": 0, "zi": 0, "xj": 0.35, "yj": 0, "zj": 3},
        # Slightly tilted column (offset 0.15 m over 3 m height)
        {"name": "C_tilt", "section": "C200", "story": "1F", "point_i": "p5", "point_j": "p6", "xi": 4, "yi": 0, "zi": 0, "xj": 4.15, "yj": 0, "zj": 3},
        # Discontinuous upper column on 2F (no column below at x=8)
        {"name": "C_float", "section": "C200", "story": "2F", "point_i": "p7", "point_j": "p8", "xi": 8, "yi": 0, "zi": 3, "xj": 8, "yj": 0, "zj": 6},
    ]
    points = [
        {"name": "p1", "x": 0, "y": 0, "z": 0},
        {"name": "p2", "x": 0, "y": 0, "z": 3},
        {"name": "p3", "x": 0.35, "y": 0, "z": 0},
        {"name": "p4", "x": 0.35, "y": 0, "z": 3},
        {"name": "p5", "x": 4, "y": 0, "z": 0},
        {"name": "p6", "x": 4.15, "y": 0, "z": 3},
        {"name": "p7", "x": 8, "y": 0, "z": 3},
        {"name": "p8", "x": 8, "y": 0, "z": 6},
    ]
    restraints = {
        "p1": [False] * 6,  # unrestrained base!
        "p3": [True, True, True, False, False, False],
        "p5": [True] * 6,
    }
    res = _audit_data(
        base_elevation=0.0,
        frames=frames,
        points=points,
        restraints=restraints,
        load_patterns=["Dead", "SDL"],
        load_cases=["Dead"],
        load_combos=[],
    )
    assert res["counts"]["missing_sections"] == 1
    assert res["counts"]["unrestrained_base_points"] == 1
    assert res["counts"]["tilted_columns"] == 1
    assert res["counts"]["close_columns"] == 1
    assert res["counts"]["discontinuous_columns"] == 1
    assert res["counts"]["unlinked_load_patterns"] == 1
    assert res["issues"]["has_load_combinations"] is False


def test_preview_model_changes_covers_all_five_gpt_cases():
    # Current ETABS model has:
    # - F_1F on 1F
    # - F_B12 on 2F (unchanged from last_import)
    # - F_B13 on 2F (engineer moved end J to x=4.50)
    # - F_NEAR1 and F_NEAR2 on 2F (two nearby candidates for unmapped source_id)
    current = [
        {"name": "F_1F", "story": "1F", "section": "B200", "xi": 0, "yi": 0, "zi": 3, "xj": 4, "yj": 0, "zj": 3},
        {"name": "F_B12", "story": "2F", "section": "B200", "xi": 0, "yi": 0, "zi": 6, "xj": 4.0, "yj": 0, "zj": 6},
        {"name": "F_B13", "story": "2F", "section": "B200", "xi": 0, "yi": 4, "zi": 6, "xj": 4.5, "yj": 4, "zj": 6},
        {"name": "F_NEAR1", "story": "2F", "section": "B200", "xi": 10, "yi": 0.1, "zi": 6, "xj": 14, "yj": 0.1, "zj": 6},
        {"name": "F_NEAR2", "story": "2F", "section": "B200", "xi": 10, "yi": -0.1, "zi": 6, "xj": 14, "yj": -0.1, "zj": 6},
    ]
    last_import = [
        ImportedFrameRecord(source_id="S1_B1", etabs_name="F_1F", story="1F", section="B200", start=(0, 0, 3), end=(4, 0, 3)),
        ImportedFrameRecord(source_id="S2_B12", etabs_name="F_B12", story="2F", section="B200", start=(0, 0, 6), end=(4.0, 0, 6)),
        ImportedFrameRecord(source_id="S2_B13", etabs_name="F_B13", story="2F", section="B200", start=(0, 4, 6), end=(4.0, 4, 6)),
    ]

    # Case 1: re-sending exact same item on 2F -> unchanged
    same = _preview_frame_diff(
        [IncomingFrame(source_id="S2_B12", story="2F", section="B200", start=(0, 0, 6), end=(4.0, 0, 6))],
        last_import,
        current,
        tolerance_m=0.02,
        candidate_radius_m=0.50,
        origin_offset=(0, 0, 0),
        scope_stories=["2F"],
    )
    assert same["items"][0]["status"] == "unchanged"
    # Case 5: Story 1F record is out of scope -> NOT reported in missing_in_scope!
    assert all(m["story"] != "1F" for m in same["missing_in_scope"])

    # Case 2: drawing moves end J of B12 by 0.20 m -> changed with moved_ends=["end"]
    moved = _preview_frame_diff(
        [IncomingFrame(source_id="S2_B12", story="2F", section="B200", start=(0, 0, 6), end=(4.2, 0, 6))],
        last_import,
        current,
        tolerance_m=0.02,
        candidate_radius_m=0.50,
        origin_offset=(0, 0, 0),
        scope_stories=["2F"],
    )
    assert moved["items"][0]["status"] == "changed"
    assert moved["items"][0]["etabs_name"] == "F_B12"
    assert moved["items"][0]["moved_ends"] == ["end"]

    # Case 3: both drawing (4.2) and engineer (4.5) moved B13 differently -> conflict showing 3 positions
    conflict = _preview_frame_diff(
        [IncomingFrame(source_id="S2_B13", story="2F", section="B200", start=(0, 4, 6), end=(4.2, 4, 6))],
        last_import,
        current,
        tolerance_m=0.02,
        candidate_radius_m=0.50,
        origin_offset=(0, 0, 0),
        scope_stories=["2F"],
    )
    assert conflict["items"][0]["status"] == "needs_review"
    assert conflict["items"][0]["reason"] == "conflict_both_modified"
    assert conflict["items"][0]["last_import"]["end"] == [4.0, 4.0, 6.0]
    assert conflict["items"][0]["incoming"]["end"] == [4.2, 4.0, 6.0]
    assert conflict["items"][0]["current_etabs"]["end"] == [4.5, 4.0, 6.0]

    # Case 4: missing source_id with 2 nearby frames -> ambiguous listing both candidates
    ambig = _preview_frame_diff(
        [IncomingFrame(source_id="NEW_UNKNOWN", story="2F", section="B200", start=(10, 0, 6), end=(14, 0, 6))],
        last_import,
        current,
        tolerance_m=0.02,
        candidate_radius_m=0.50,
        origin_offset=(0, 0, 0),
        scope_stories=["2F"],
    )
    assert ambig["items"][0]["status"] == "needs_review"
    assert ambig["items"][0]["reason"] == "ambiguous_missing_source_id"
    assert {c["etabs_name"] for c in ambig["items"][0]["candidates"]} == {"F_NEAR1", "F_NEAR2"}

    # Added frame far from any existing frame
    added = _preview_frame_diff(
        [IncomingFrame(source_id="BRAND_NEW", story="2F", section="B200", start=(20, 20, 6), end=(24, 20, 6))],
        last_import,
        current,
        tolerance_m=0.02,
        candidate_radius_m=0.50,
        origin_offset=(0, 0, 0),
        scope_stories=["2F"],
    )
    assert added["items"][0]["status"] == "added"
