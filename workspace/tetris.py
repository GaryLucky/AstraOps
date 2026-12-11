"""俄罗斯方块（Tetris）—— 单文件实现，仅用 Python 标准库。

结构分两层，刻意分离以便无头测试：
    * 纯逻辑层：SHAPES / Piece / Board / Game（不 import tkinter）
    * 渲染层：TetrisApp（tkinter，只在 main() 里创建窗口）

运行：
    python tetris.py

操作：
    ← →      左右移动
    ↓        软降（+1 分/格）
    ↑ / X    顺时针旋转
    Z        逆时针旋转
    空格     硬降（+2 分/格）
    P        暂停 / 继续
    R        重新开始
    Esc      退出
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

COLS = 10
ROWS = 20

EMPTY = "."

# 7 种方块的初始形状（用 4x4 或最小包围盒表示，坐标 (x, y)）
SHAPES: dict[str, tuple[tuple[int, int], ...]] = {
    "I": ((0, 0), (1, 0), (2, 0), (3, 0)),
    "O": ((0, 0), (1, 0), (0, 1), (1, 1)),
    "T": ((0, 0), (1, 0), (2, 0), (1, 1)),
    "S": ((1, 0), (2, 0), (0, 1), (1, 1)),
    "Z": ((0, 0), (1, 0), (1, 1), (2, 1)),
    "J": ((0, 0), (0, 1), (1, 1), (2, 1)),
    "L": ((2, 0), (0, 1), (1, 1), (2, 1)),
}

COLORS: dict[str, str] = {
    "I": "#29c5f6",
    "O": "#f7d117",
    "T": "#a45cf7",
    "S": "#3ec13e",
    "Z": "#f04438",
    "J": "#3b6ef0",
    "L": "#f79009",
}

# 消行得分（1/2/3/4 行）
LINE_SCORES = {1: 100, 2: 300, 3: 500, 4: 800}

# 简易墙踢偏移：旋转失败时依次尝试这些水平偏移
KICKS = (0, -1, 1, -2, 2)


# ---------------------------------------------------------------------------
# 纯逻辑层
# ---------------------------------------------------------------------------


def rotate_cells(cells: tuple[tuple[int, int], ...], clockwise: bool = True) -> tuple[tuple[int, int], ...]:
    """绕单元格包围盒旋转 3x3 网格内的坐标。

    统一把坐标视作 3x3 网格中相对原点的位置，顺时针 (x, y) -> (y, -x)，
    逆时针 (x, y) -> (-y, x)。I 块 4 格靠墙踢补偿。
    """
    if clockwise:
        return tuple((y, -x) for x, y in cells)
    return tuple((-y, x) for x, y in cells)


@dataclass
class Piece:
    """一个活动方块：kind + 旋转后形状 + 左上角锚点。"""

    kind: str
    cells: tuple[tuple[int, int], ...]
    x: int
    y: int

    @property
    def color(self) -> str:
        return COLORS[self.kind]

    def blocks(self) -> list[tuple[int, int]]:
        """方块占据的绝对棋盘坐标。"""
        return [(self.x + cx, self.y + cy) for cx, cy in self.cells]

    def rotated(self, clockwise: bool = True) -> "Piece":
        return Piece(self.kind, rotate_cells(self.cells, clockwise), self.x, self.y)

    def moved(self, dx: int, dy: int) -> "Piece":
        return Piece(self.kind, self.cells, self.x + dx, self.y + dy)


class SevenBag:
    """标准 7-bag 随机：每 7 个方块把 7 种各发一次，避免长时间不出某块。"""

    KINDS = tuple(SHAPES)

    def __init__(self, rng: random.Random | None = None) -> None:
        self.rng = rng or random.Random()
        self._bag: list[str] = []

    def next(self) -> str:
        if not self._bag:
            self._bag = list(self.KINDS)
            self.rng.shuffle(self._bag)
        return self._bag.pop()


class Game:
    """棋盘 + 当前/下一个方块 + 计分。不含任何界面代码。"""

    def __init__(self, rng: random.Random | None = None) -> None:
        self.rng = rng or random.Random()
        self.bag = SevenBag(self.rng)
        self.reset()

    # -- 初始化 ---------------------------------------------------------
    def reset(self) -> None:
        self.grid: list[list[str]] = [[EMPTY] * COLS for _ in range(ROWS)]
        self.score = 0
        self.lines = 0
        self.level = 1
        self.game_over = False
        self.paused = False
        self.next_kind = self.bag.next()
        self.piece: Piece | None = None
        self._spawn()

    def _spawn(self) -> None:
        kind = self.next_kind
        self.next_kind = self.bag.next()
        cells = SHAPES[kind]
        # 横向居中，从顶部冒出
        width = max(cx for cx, _ in cells) + 1
        x = (COLS - width) // 2
        piece = Piece(kind, cells, x, 0)
        self.piece = piece
        if self.collides(piece):
            self.game_over = True
            self.piece = None

    # -- 碰撞 -----------------------------------------------------------
    def collides(self, piece: Piece) -> bool:
        for bx, by in piece.blocks():
            if bx < 0 or bx >= COLS or by >= ROWS:
                return True
            if by >= 0 and self.grid[by][bx] != EMPTY:
                return True
        return False

    # -- 操作 -----------------------------------------------------------
    def move(self, dx: int) -> bool:
        if self.game_over or self.paused or self.piece is None:
            return False
        cand = self.piece.moved(dx, 0)
        if self.collides(cand):
            return False
        self.piece = cand
        return True

    def rotate(self, clockwise: bool = True) -> bool:
        if self.game_over or self.paused or self.piece is None:
            return False
        base = self.piece.rotated(clockwise)
        for kick in KICKS:
            cand = Piece(base.kind, base.cells, base.x + kick, base.y)
            if not self.collides(cand):
                self.piece = cand
                return True
        return False

    def soft_drop(self) -> bool:
        """下移一格；得分 +1。触底返回 False。"""
        if self.game_over or self.paused or self.piece is None:
            return False
        cand = self.piece.moved(0, 1)
        if self.collides(cand):
            return False
        self.piece = cand
        self.score += 1
        return True

    def hard_drop(self) -> int:
        """直落到底并锁定，返回下落格数（每格 +2 分）。"""
        if self.game_over or self.paused or self.piece is None:
            return 0
        dropped = 0
        while True:
            cand = self.piece.moved(0, 1)
            if self.collides(cand):
                break
            self.piece = cand
            dropped += 1
        self.score += dropped * 2
        self.lock()
        return dropped

    def ghost_y(self) -> int:
        """幽灵方块（落点预览）的 y。"""
        if self.piece is None:
            return 0
        y = self.piece.y
        probe = Piece(self.piece.kind, self.piece.cells, self.piece.x, y)
        while not self.collides(probe.moved(0, 1)):
            y += 1
            probe = Piece(self.piece.kind, self.piece.cells, self.piece.x, y)
        return y

    def lock(self) -> None:
        """把当前方块写进棋盘、消行、生成下一块。"""
        if self.piece is None:
            return
        for bx, by in self.piece.blocks():
            if 0 <= by < ROWS and 0 <= bx < COLS:
                self.grid[by][bx] = self.piece.kind
        cleared = self.clear_lines()
        if cleared:
            self.score += LINE_SCORES[cleared] * self.level
            self.lines += cleared
            self.level = 1 + self.lines // 10
        self.piece = None
        self._spawn()

    def clear_lines(self) -> int:
        """删除满行，返回删除行数。"""
        kept = [row for row in self.grid if any(cell == EMPTY for cell in row)]
        cleared = ROWS - len(kept)
        if cleared:
            self.grid = [[EMPTY] * COLS for _ in range(cleared)] + kept
        return cleared

    def tick(self, gravity: bool = True) -> None:
        """主循环一步：尝试下落一格，失败则锁定。"""
        if self.game_over or self.paused or self.piece is None:
            return
        if gravity and not self.soft_drop_raw():
            self.lock()

    def soft_drop_raw(self) -> bool:
        """下落一格但不加分（重力用）。"""
        cand = self.piece.moved(0, 1)  # type: ignore[union-attr]
        if self.collides(cand):
            return False
        self.piece = cand
        return True

    @property
    def delay_ms(self) -> int:
        """随等级加速，下限 80ms。"""
        return max(80, 600 - (self.level - 1) * 55)

    def toggle_pause(self) -> None:
        if not self.game_over:
            self.paused = not self.paused


# ---------------------------------------------------------------------------
# 渲染层
# ---------------------------------------------------------------------------


def _build_gui(tk):
    """返回 TetrisApp 类；tk 可注入假实现用于无头测试。"""

    class TetrisApp:
        CELL = 28
        PAD = 20

        def __init__(self, root) -> None:
            self.root = root
            self.game = Game()
            self._after_id = None
            root.title("俄罗斯方块 — AstraOps")
            root.resizable(False, False)
            root.configure(bg="#101418")

            board_w = COLS * self.CELL
            board_h = ROWS * self.CELL
            self.canvas = tk.Canvas(
                root, width=board_w, height=board_h,
                bg="#161b22", highlightthickness=0,
            )
            self.canvas.grid(row=0, column=0, padx=(self.PAD, 10), pady=self.PAD)

            side = tk.Frame(root, bg="#101418")
            side.grid(row=0, column=1, sticky="n", padx=(0, self.PAD), pady=self.PAD)

            self.hud = tk.Label(
                side, text="", justify="left", anchor="w",
                font=("Consolas", 11), fg="#e6edf3", bg="#101418",
            )
            self.hud.pack(anchor="w")

            tk.Label(side, text="NEXT", font=("Consolas", 10, "bold"),
                     fg="#8b949e", bg="#101418").pack(anchor="w", pady=(16, 4))
            self.preview = tk.Canvas(
                side, width=4 * self.CELL, height=4 * self.CELL,
                bg="#161b22", highlightthickness=0,
            )
            self.preview.pack(anchor="w")

            self.msg = tk.Label(
                side, text="", font=("Consolas", 11, "bold"),
                fg="#f7d117", bg="#101418", justify="left",
            )
            self.msg.pack(anchor="w", pady=(16, 0))

            tk.Label(
                side,
                text="← → 移动   ↓ 软降   ↑/X 旋转\n空格 硬降   P 暂停   R 重开",
                font=("Consolas", 9), fg="#6e7681", bg="#101418",
                justify="left",
            ).pack(anchor="w", pady=(20, 0))

            root.bind("<Left>", lambda e: self._act("left"))
            root.bind("<Right>", lambda e: self._act("right"))
            root.bind("<Down>", lambda e: self._act("down"))
            root.bind("<Up>", lambda e: self._act("rotate_cw"))
            root.bind("<x>", lambda e: self._act("rotate_cw"))
            root.bind("<X>", lambda e: self._act("rotate_cw"))
            root.bind("<z>", lambda e: self._act("rotate_ccw"))
            root.bind("<Z>", lambda e: self._act("rotate_ccw"))
            root.bind("<space>", lambda e: self._act("hard"))
            root.bind("<p>", lambda e: self._act("pause"))
            root.bind("<P>", lambda e: self._act("pause"))
            root.bind("<r>", lambda e: self._act("restart"))
            root.bind("<R>", lambda e: self._act("restart"))
            root.bind("<Escape>", lambda e: root.destroy())

            self.draw()
            self.schedule()

        # -- 输入 -------------------------------------------------------
        def _act(self, action: str) -> None:
            g = self.game
            if action == "left":
                g.move(-1)
            elif action == "right":
                g.move(1)
            elif action == "down":
                g.soft_drop()
            elif action == "rotate_cw":
                g.rotate(True)
            elif action == "rotate_ccw":
                g.rotate(False)
            elif action == "hard":
                g.hard_drop()
            elif action == "pause":
                g.toggle_pause()
            elif action == "restart":
                g.reset()
            self.draw()

        # -- 主循环 -----------------------------------------------------
        def schedule(self) -> None:
            self._after_id = self.root.after(self.game.delay_ms, self._tick)

        def _tick(self) -> None:
            self.game.tick()
            self.draw()
            self.schedule()

        # -- 绘制 -------------------------------------------------------
        def _cell(self, gx: int, gy: int, color: str, outline: str = "") -> None:
            c = self.CELL
            x0, y0 = gx * c, gy * c
            self.canvas.create_rectangle(
                x0 + 1, y0 + 1, x0 + c - 1, y0 + c - 1,
                fill=color, outline=outline or color,
            )

        def draw(self) -> None:
            g = self.game
            c = self.CELL
            self.canvas.delete("all")

            # 网格线
            for gx in range(COLS + 1):
                self.canvas.create_line(gx * c, 0, gx * c, ROWS * c, fill="#21262d")
            for gy in range(ROWS + 1):
                self.canvas.create_line(0, gy * c, COLS * c, gy * c, fill="#21262d")

            # 已锁定的方块
            for gy in range(ROWS):
                for gx in range(COLS):
                    kind = g.grid[gy][gx]
                    if kind != EMPTY:
                        self._cell(gx, gy, COLORS[kind])

            # 幽灵落点
            if g.piece is not None and not g.game_over:
                gy_ghost = g.ghost_y()
                for cx, cy in g.piece.cells:
                    px, py = g.piece.x + cx, gy_ghost + cy
                    if 0 <= py < ROWS:
                        self._cell(px, py, "#161b22", outline="#30363d")

            # 当前方块
            if g.piece is not None:
                for bx, by in g.piece.blocks():
                    if 0 <= by < ROWS:
                        self._cell(bx, by, g.piece.color)

            # HUD
            self.hud.config(
                text=(
                    f"分数   {g.score:>7}\n"
                    f"行数   {g.lines:>7}\n"
                    f"等级   {g.level:>7}"
                )
            )

            # NEXT 预览
            self.preview.delete("all")
            kind = g.next_kind
            cells = SHAPES[kind]
            w = max(cx for cx, _ in cells) + 1
            off_x = (4 - w) // 2
            for cx, cy in cells:
                x0 = (cx + off_x) * self.CELL
                y0 = (cy + 1) * self.CELL
                self.preview.create_rectangle(
                    x0 + 1, y0 + 1, x0 + self.CELL - 1, y0 + self.CELL - 1,
                    fill=COLORS[kind], outline=COLORS[kind],
                )

            if g.game_over:
                self.msg.config(text="GAME OVER\n按 R 重开", fg="#f04438")
            elif g.paused:
                self.msg.config(text="PAUSED\n按 P 继续", fg="#f7d117")
            else:
                self.msg.config(text="")

    return TetrisApp


def main() -> None:  # pragma: no cover
    import tkinter as tk

    TetrisApp = _build_gui(tk)
    root = tk.Tk()
    TetrisApp(root)
    root.mainloop()


if __name__ == "__main__":  # pragma: no cover
    main()
