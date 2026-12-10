"""贪吃蛇 —— 单文件实现，仅依赖 Python 标准库（tkinter）。

运行：
    python snake.py

操作：
    方向键 / WASD  移动
    空格           暂停 / 继续
    R              重开一局
    Esc            退出

设计要点：
    * 蛇身用 collections.deque 存 (col, row) 网格坐标，移动时 append 新头、pop 旧尾，
      O(1) 完成「前进」与「变长」两种情形。
    * 用「待处理方向队列」而不是直接改方向，避免一帧内连按两次键导致 180 度自撞。
    * 游戏循环由 tkinter 的 after() 驱动，不用 sleep + 多线程，避免界面卡死。
"""

from __future__ import annotations

import random
import tkinter as tk
from collections import deque
from dataclasses import dataclass
from enum import Enum

# ---------------------------------------------------------------- 配置

CELL = 24                       # 单格像素
COLS, ROWS = 28, 22             # 网格尺寸
BASE_DELAY_MS = 130             # 初始每步间隔（毫秒）
MIN_DELAY_MS = 55               # 速度上限
SPEEDUP_PER_FOOD = 4            # 每吃一个食物提速多少毫秒

COLOR_BG = "#101418"
COLOR_GRID = "#1a2028"
COLOR_SNAKE_HEAD = "#5ef08a"
COLOR_SNAKE_BODY = "#2fbf66"
COLOR_FOOD = "#ff5d5d"
COLOR_HUD = "#c8d2dc"
COLOR_OVER = "#ffd166"


class Direction(Enum):
    UP = (0, -1)
    DOWN = (0, 1)
    LEFT = (-1, 0)
    RIGHT = (1, 0)

    @property
    def opposite(self) -> "Direction":
        dx, dy = self.value
        for d in Direction:
            if d.value == (-dx, -dy):
                return d
        raise AssertionError("unreachable")


# 键盘映射：先方向键，再 WASD
KEYMAP = {
    "Up": Direction.UP, "Down": Direction.DOWN,
    "Left": Direction.LEFT, "Right": Direction.RIGHT,
    "w": Direction.UP, "s": Direction.DOWN,
    "a": Direction.LEFT, "d": Direction.RIGHT,
    "W": Direction.UP, "S": Direction.DOWN,
    "A": Direction.LEFT, "D": Direction.RIGHT,
}


# ---------------------------------------------------------------- 纯逻辑层
# 这一层不碰 tkinter，因此可以在无图形环境下单独测试。

@dataclass
class GameLogic:
    """贪吃蛇的全部规则，与渲染解耦。"""

    cols: int = COLS
    rows: int = ROWS
    rng: random.Random | None = None

    def __post_init__(self) -> None:
        if self.rng is None:
            self.rng = random.Random()
        self.reset()

    # -- 生命周期 -------------------------------------------------

    def reset(self) -> None:
        cx, cy = self.cols // 2, self.rows // 2
        self.snake: deque[tuple[int, int]] = deque([
            (cx, cy), (cx - 1, cy), (cx - 2, cy),
        ])
        self.direction: Direction = Direction.RIGHT
        self.pending: deque[Direction] = deque()
        self.score: int = 0
        self.alive: bool = True
        self.food: tuple[int, int] = self._spawn_food()

    # -- 食物 -----------------------------------------------------

    def _spawn_food(self) -> tuple[int, int]:
        occupied = set(self.snake)
        empty = [
            (c, r)
            for r in range(self.rows)
            for c in range(self.cols)
            if (c, r) not in occupied
        ]
        if not empty:                      # 通关：蛇填满整个棋盘
            return (-1, -1)
        return self.rng.choice(empty)

    # -- 输入 -----------------------------------------------------

    def turn(self, new_dir: Direction) -> None:
        """记录一个转向请求，真正的结算在 step() 里。"""
        if len(self.pending) >= 2:         # 最多缓冲两次按键，防止疯狂连按
            return
        last = self.pending[-1] if self.pending else self.direction
        if new_dir is last or new_dir is last.opposite:
            return
        self.pending.append(new_dir)

    # -- 推进 -----------------------------------------------------

    def step(self) -> bool:
        """推进一帧。返回 True 表示这一步吃到了食物。"""
        if not self.alive:
            return False

        if self.pending:
            self.direction = self.pending.popleft()

        dx, dy = self.direction.value
        hx, hy = self.snake[0]
        new_head = (hx + dx, hy + dy)

        # 撞墙
        if not (0 <= new_head[0] < self.cols and 0 <= new_head[1] < self.rows):
            self.alive = False
            return False

        ate = new_head == self.food

        # 自撞：尾巴这一格在本帧会移走，所以没吃到食物时撞尾是合法的
        body = set(self.snake)
        if not ate:
            body.discard(self.snake[-1])
        if new_head in body:
            self.alive = False
            return False

        self.snake.appendleft(new_head)
        if ate:
            self.score += 1
            self.food = self._spawn_food()
        else:
            self.snake.pop()

        if self.food == (-1, -1):          # 填满棋盘算通关，不判死
            self.alive = False
        return ate

    @property
    def delay_ms(self) -> int:
        return max(MIN_DELAY_MS, BASE_DELAY_MS - self.score * SPEEDUP_PER_FOOD)


# ---------------------------------------------------------------- 渲染 + 主循环

class SnakeApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("贪吃蛇")
        self.root.resizable(False, False)
        self.root.configure(bg=COLOR_BG)

        width = COLS * CELL
        height = ROWS * CELL
        self.canvas = tk.Canvas(
            root, width=width, height=height,
            bg=COLOR_BG, highlightthickness=0,
        )
        self.canvas.pack()

        self.logic = GameLogic()
        self.paused = False
        self.best = 0
        self._after_id: str | None = None

        self.root.bind("<Key>", self._on_key)
        self._draw()
        self._schedule()

    # -- 键盘 -----------------------------------------------------

    def _on_key(self, event: tk.Event) -> None:
        key = event.keysym
        if key == "Escape":
            self.root.destroy()
            return
        if key in ("space", "Space"):
            self.paused = not self.paused
            if not self.paused:
                self._schedule()
            self._draw()
            return
        if key in ("r", "R"):
            self._restart()
            return
        direction = KEYMAP.get(key)
        if direction and not self.paused:
            self.logic.turn(direction)

    # -- 循环 -----------------------------------------------------

    def _schedule(self) -> None:
        if self._after_id is not None:
            self.root.after_cancel(self._after_id)
        if self.paused or not self.logic.alive:
            self._after_id = None
            return
        self._after_id = self.root.after(self.logic.delay_ms, self._tick)

    def _tick(self) -> None:
        self._after_id = None
        if self.paused or not self.logic.alive:
            return
        self.logic.step()
        if not self.logic.alive:
            self.best = max(self.best, self.logic.score)
        self._draw()
        self._schedule()

    def _restart(self) -> None:
        self.logic.reset()
        self.paused = False
        self._draw()
        self._schedule()

    # -- 绘制 -----------------------------------------------------

    def _draw(self) -> None:
        c = self.canvas
        c.delete("all")
        self._draw_grid()

        fx, fy = self.logic.food
        if fx >= 0:
            c.create_oval(
                fx * CELL + 4, fy * CELL + 4,
                (fx + 1) * CELL - 4, (fy + 1) * CELL - 4,
                fill=COLOR_FOOD, outline="",
            )

        for i, (x, y) in enumerate(self.logic.snake):
            color = COLOR_SNAKE_HEAD if i == 0 else COLOR_SNAKE_BODY
            c.create_rectangle(
                x * CELL + 1, y * CELL + 1,
                (x + 1) * CELL - 1, (y + 1) * CELL - 1,
                fill=color, outline="",
            )

        self._draw_hud()

        if not self.logic.alive:
            c.create_text(
                COLS * CELL / 2, ROWS * CELL / 2 - 14,
                text="GAME OVER", fill=COLOR_OVER,
                font=("Consolas", 26, "bold"),
            )
            c.create_text(
                COLS * CELL / 2, ROWS * CELL / 2 + 22,
                text=f"得分 {self.logic.score}    按 R 重开",
                fill=COLOR_HUD, font=("Consolas", 13),
            )
        elif self.paused:
            c.create_text(
                COLS * CELL / 2, ROWS * CELL / 2,
                text="PAUSED", fill=COLOR_OVER,
                font=("Consolas", 22, "bold"),
            )

    def _draw_grid(self) -> None:
        c = self.canvas
        for x in range(1, COLS):
            c.create_line(x * CELL, 0, x * CELL, ROWS * CELL, fill=COLOR_GRID)
        for y in range(1, ROWS):
            c.create_line(0, y * CELL, COLS * CELL, y * CELL, fill=COLOR_GRID)

    def _draw_hud(self) -> None:
        self.canvas.create_text(
            8, 8, anchor="nw",
            text=f"分数 {self.logic.score}   最高 {max(self.best, self.logic.score)}",
            fill=COLOR_HUD, font=("Consolas", 12),
        )


def main() -> None:
    root = tk.Tk()
    SnakeApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
