"""Call the tool code against fake in-process COM objects built from the real ETABS type library.

This checks argument order and comtypes return shapes without opening ETABS.
Skipped where ETABS is not installed.
"""

import pytest

from etabs_mcp import com


@pytest.fixture(scope="module")
def api():
    try:
        com._helper()
        import comtypes.gen.ETABSv1 as module
    except Exception:
        pytest.skip("ETABS is not installed")
    return module


def _pointer(obj, interface):
    return obj.QueryInterface(interface)


def test_inout_arrays_come_back_before_return_code(api):
    import comtypes

    class FakeStory(comtypes.COMObject):
        _com_interfaces_ = [api.cStory]

        def GetNameList(self, this, number, names, ret):
            number[0] = 0
            ret[0] = 0
            return 0

    fake = _pointer(FakeStory(), api.cStory)
    result = fake.GetNameList()
    assert len(result) == 3 and result[0] == 0 and result[-1] == 0


def test_frame_add_by_coord_argument_order(api):
    import comtypes

    seen = {}

    class FakeFrame(comtypes.COMObject):
        _com_interfaces_ = [api.cFrameObj]

        def AddByCoord(self, this, xi, yi, zi, xj, yj, zj, name, prop, user, csys, ret):
            seen.update(coords=(xi, yi, zi, xj, yj, zj), prop=prop, csys=csys)
            ret[0] = 0
            return 0

    fake = _pointer(FakeFrame(), api.cFrameObj)
    name, = com.check(fake.AddByCoord(0, 0, 0, 1, 2, 3, "", "B1"), "AddByCoord")
    assert seen == {"coords": (0, 0, 0, 1, 2, 3), "prop": "B1", "csys": "Global"}
