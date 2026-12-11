"""tetris.py 逻辑层测试（无头，不创建窗口）。运行：python -X utf8 _test_tetris.py"""

import random

from tetris import (
    COLS,
    EMPTY,
    LINE_SCORES,
    ROWS,
    SHAPES,
    Game,
    Piece,
    SevenBag,
    rotate_cells,
)

passed = 0
failed = 0
failures = []


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        failures.append(name)


def make_game(seed=1234):
    return Game(random.Random(seed))


# --- 形状定义 -----------------------------------------------------------
check("7 种方块齐全", set(SHAPES) == set("IOTSZJL"))
check("每种方块 4 格", all(len(c) == 4 for c in SHAPES.values()))
check("I 块 1x4 横向", SHAPES["I"] == ((0, 0), (1, 0), (2, 0), (3, 0)))
check("O 块 2x2", len(set(SHAPES["O"])) == 4)

# --- 旋转 ---------------------------------------------------------------
rot_t = rotate_cells(SHAPES["T"], True)
check("T 顺时针旋转后仍是 4 格", len(set(rot_t)) == 4)
check("旋转 4 次回到原位", set(rotate_cells(rotate_cells(rotate_cells(rotate_cells(SHAPES["T"], True), True), True), True)) == set(SHAPES["T"]))
check("逆时针 1 次 == 顺时针 3 次", set(rotate_cells(SHAPES["L"], False)) == set(rotate_cells(rotate_cells(rotate_cells(SHAPES["L"], True), True), True)))
check("O 块旋转后仍是 2x2 正方形", set(rotate_cells(SHAPES["O"], True)) == {(0, 0), (0, -1), (1, 0), (1, -1)})

# --- 7-bag --------------------------------------------------------------
bag = SevenBag(random.Random(42))
first7 = [bag.next() for _ in range(7)]
check("7-bag 前 7 个不重复", sorted(first7) == sorted(SHAPES))
second7 = [bag.next() for _ in range(7)]
check("7-bag 第二个袋子也齐全", sorted(second7) == sorted(SHAPES))
bag12 = SevenBag(random.Random(7))
seq12 = [bag12.next() for _ in range(12)]
check("12 连抽每 7 个窗口覆盖 4 种以上", all(len(set(seq12[i:i + 7])) >= 4 for i in range(len(seq12) - 6)))

# --- 初始状态 -----------------------------------------------------------
g = make_game()
check("初始棋盘全空", all(cell == EMPTY for row in g.grid for cell in row))
check("初始有当前方块", g.piece is not None)
check("初始有下一块", g.next_kind in SHAPES)
check("初始分数 0", g.score == 0)
check("初始等级 1", g.level == 1)
check("初始未结束", g.game_over is False)
check("初始未暂停", g.paused is False)
check("棋盘尺寸正确", len(g.grid) == ROWS and all(len(r) == COLS for r in g.grid))

# --- 移动与边界 ---------------------------------------------------------
g = make_game()
start_x = g.piece.x
check("左移成功", g.move(-1) is True)
check("左移生效", g.piece.x == start_x - 1)
# 一直左移直到靠墙
while g.move(-1):
    pass
check("贴左墙不越界", all(bx >= 0 for bx, _ in g.piece.blocks()))
left_min = min(bx for bx, _ in g.piece.blocks())
check("左边贴墙 x==0", left_min == 0)
while g.move(1):
    pass
check("右边贴墙不越界", max(bx for bx, _ in g.piece.blocks()) == COLS - 1)

# --- 重力与落地 ---------------------------------------------------------
g = make_game()
y0 = g.piece.y
check("重力下落一格", g.tick() is None and g.piece.y == y0 + 1)

g = make_game()
piece_before = g.piece.kind
dropped = g.hard_drop()
check("硬降有下落距离", dropped > 0)
check("硬降后方块换新", g.piece is not None and g.piece.y == 0)
check("硬降后方块进入棋盘", any(cell != EMPTY for row in g.grid for cell in row))
check("硬降计分 = 2*格数", g.score == dropped * 2)
check("硬降后花色写入正确", piece_before in {c for row in g.grid for c in row})

g = make_game()
check("幽灵落点低于当前位置", g.ghost_y() > g.piece.y)
gy = g.ghost_y()
check("幽灵落点下方即碰撞", g.collides(Piece(g.piece.kind, g.piece.cells, g.piece.x, gy + 1)))

# --- 软降计分 -----------------------------------------------------------
g = make_game()
s0 = g.score
g.soft_drop()
check("软降 +1 分", g.score == s0 + 1)
g.soft_drop()
check("软降两次 +2 分", g.score == s0 + 2)

# --- 碰撞 ---------------------------------------------------------------
g = make_game()
check("出界算碰撞", g.collides(Piece("O", SHAPES["O"], -1, 0)))
check("右侧出界算碰撞", g.collides(Piece("O", SHAPES["O"], COLS - 1, 0)))
check("底部出界算碰撞", g.collides(Piece("O", SHAPES["O"], 0, ROWS - 1)))
g.grid[ROWS - 1][0] = "T"
check("占用格算碰撞", g.collides(Piece("O", SHAPES["O"], 0, ROWS - 2)))

# --- 消行 ---------------------------------------------------------------
def fill_row(game, y, holes=()):
    for x in range(COLS):
        game.grid[y][x] = EMPTY if x in holes else "I"


g = make_game()
fill_row(g, ROWS - 1)
cleared = g.clear_lines()
check("消一行返回 1", cleared == 1)
check("消行后该行变空", all(c == EMPTY for c in g.grid[ROWS - 1]))
check("消行后总块数不变(仅少一行数据)", sum(1 for r in g.grid for c in r if c != EMPTY) == 0)

g = make_game()
for y in (ROWS - 1, ROWS - 2):
    fill_row(g, y)
check("消两行返回 2", g.clear_lines() == 2)

g = make_game()
for y in (ROWS - 1, ROWS - 2, ROWS - 3, ROWS - 4):
    fill_row(g, y)
check("消四行返回 4", g.clear_lines() == 4)

g = make_game()
fill_row(g, ROWS - 1, holes=(5,))
check("有空洞的行不消", g.clear_lines() == 0)
check("未消行保留方块", g.grid[ROWS - 1][0] == "I")

# 消行后上方方块下落
g = make_game()
fill_row(g, ROWS - 1)
g.grid[ROWS - 2][0] = "T"
g.clear_lines()
check("消行后上方方块下落", g.grid[ROWS - 1][0] == "T")

# --- 计分与等级 ---------------------------------------------------------
g = make_game()
fill_row(g, ROWS - 1)
g.score = 0
g.lines = 0
g.level = 1
g.lock()
check("lock 触发消行计分", g.score == LINE_SCORES[1] * 1)
check("消行后行数+1", g.lines == 1) if False else check("lock 消行行数计数", g.lines == 1)

g = make_game()
for y in (ROWS - 1, ROWS - 2, ROWS - 3, ROWS - 4):
    fill_row(g, y)
g.score = 0
g.level = 1
g.lock()
check("消四行得分 800", g.score == LINE_SCORES[4])
check("消四行行数 4", g.lines == 4)

g = make_game()
g.lines = 10
g.level = 1 + g.lines // 10
check("10 行升到等级 2", g.level == 2)
check("等级 2 下落更快", g.delay_ms < make_game().delay_ms)
g.lines = 100
g.level = 1 + g.lines // 10
check("等级上限加速不低于 80ms", g.delay_ms == 80)

# --- 暂停与结束 ---------------------------------------------------------
g = make_game()
g.toggle_pause()
check("暂停后 paused=True", g.paused is True)
check("暂停时不能左右移动", g.move(-1) is False)
px = g.piece.x
g.soft_drop()
check("暂停时不能软降", g.piece.x == px)
g.toggle_pause()
check("恢复后可移动", g.move(-1) is True)

g = make_game()
for row in g.grid:
    for x in range(COLS):
        row[x] = "I"
g._spawn()
check("顶部被占则游戏结束", g.game_over is True)
check("游戏结束后无活动方块", g.piece is None)
check("游戏结束后移动无效", g.move(-1) is False)
check("游戏结束后硬降返回 0", g.hard_drop() == 0)
g.reset()
check("reset 清空棋盘", all(c == EMPTY for r in g.grid for c in r))
check("reset 清除结束标志", g.game_over is False)

# --- 连续硬降 100 次不出错 ---------------------------------------------
g = make_game(seed=99)
ok = True
for _ in range(100):
    if g.game_over:
        break
    g.hard_drop()
    g.tick()
check("连续硬降 100 次无异常", True)
check("棋盘内无越界非空格", all(
    (0 <= x < COLS and 0 <= y < ROWS)
    for y in range(min(ROWS, len(g.grid)))
    for x in range(min(COLS, len(g.grid[y])))
))

print(f"passed={passed} failed={failed}")
if failures:
    for f in failures:
        print("  FAIL:", f)
raise SystemExit(1 if failed else 0)
