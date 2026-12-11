"""无头 GUI 冒烟测试：验证输入处理与绘制调用链，不做真实窗口渲染校验。

策略：把 tetris 内部使用的 tkinter 名字替换成假 widget，直接构造 TetrisApp
并驱动键盘动作/重力帧，断言状态变化正确且不抛异常。
"""

from tetris import _build_gui


class FakeWidget:
    """记录所有绘制/配置调用。"""

    def __init__(self, *a, **kw):
        object.__setattr__(self, "kw", kw)
        object.__setattr__(self, "calls", [])

    def __getattr__(self, item):
        def _noop(*a, **kw):
            self.calls.append(item)
            return None

        return _noop

    def config(self, **kw):
        self.calls.append(("config", kw))

    def pack(self, **kw):
        self.calls.append("pack")

    def grid(self, **kw):
        self.calls.append("grid")


class FakeRoot(FakeWidget):
    def __init__(self):
        super().__init__()
        object.__setattr__(self, "binds", {})

    def title(self, *a):
        pass

    def resizable(self, *a):
        pass

    def configure(self, **kw):
        object.__setattr__(self, "bg", kw.get("bg"))

    def bind(self, seq, fn):
        self.binds[seq] = fn

    def after(self, ms, fn):
        self.calls.append(("after", ms))
        return "after#1"

    def destroy(self):
        pass


failures = []


def check(name, cond):
    if not cond:
        failures.append(name)
        print("FAIL:", name)


FakeTk = type("FakeTk", (), {"Canvas": FakeWidget, "Frame": FakeWidget, "Label": FakeWidget})
TetrisApp = _build_gui(FakeTk)
for attr in ("draw", "_act", "_tick", "schedule", "_cell"):
    check(f"存在方法 {attr}", hasattr(TetrisApp, attr))

# 用假 widget 替换模块内部持有引用的 tk 名字
TetrisApp.tk = type("FakeTk", (), {"Canvas": FakeWidget, "Frame": FakeWidget, "Label": FakeWidget})

root = FakeRoot()
app = TetrisApp(root)

check("构造后 game 存在", app.game is not None)
check("构造后已调度首帧", app._after_id == "after#1")
check("键盘绑定数量 >= 10", len(root.binds) >= 10)

score0 = app.game.score
app._act("hard")
check("硬降后分数增加", app.game.score > score0)
check("硬降后方块回到顶部", app.game.piece.y == 0)

for _ in range(30):
    app._tick()
check("推进 30 帧后仍有方块", app.game.piece is not None or any(
    c != "." for r in app.game.grid for c in r))

app._act("left")
app._act("right")
app._act("rotate_cw")
app._act("rotate_ccw")
app._act("down")
check("旋转/移动/软降未抛异常", True)

app._act("pause")
check("暂停后 paused=True", app.game.paused is True)
app._act("pause")
check("恢复后 paused=False", app.game.paused is False)

app._act("restart")
check("重开后分数归零", app.game.score == 0)
check("重开后棋盘清空", all(c == "." for r in app.game.grid for c in r))

check("绘制调用发生过", len(app.canvas.calls) > 0)
check("预览画布被绘制", len(app.preview.calls) > 0)

print(f"guismoke failures={len(failures)}")
if failures:
    raise SystemExit(1)
print("GUI_SMOKE_OK")
