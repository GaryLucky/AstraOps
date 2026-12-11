"""snake.py 的纯逻辑层验证（无头环境可运行，不打开窗口）。"""

import random
import sys

from snake import BASE_DELAY_MS, MIN_DELAY_MS, Direction, GameLogic

ok, fail = 0, 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  PASS  {name}")
    else:
        fail += 1
        print(f"  FAIL  {name}")


def new_game(seed=0):
    return GameLogic(rng=random.Random(seed))


print("[1] 初始状态")
g = new_game()
check("长度 3", len(g.snake) == 3)
check("方向向右", g.direction is Direction.RIGHT)
check("存活", g.alive is True)
check("分数 0", g.score == 0)
check("食物不在蛇身上", g.food not in set(g.snake))
check("食物在棋盘内", 0 <= g.food[0] < g.cols and 0 <= g.food[1] < g.rows)

print("[2] 前进：头进尾出，长度不变")
g = new_game()
head0 = g.snake[0]
g.step()
check("长度不变", len(g.snake) == 3)
check("头右移一格", g.snake[0] == (head0[0] + 1, head0[1]))
check("旧头变第二节", g.snake[1] == head0)

print("[3] 吃食物：长度 +1，分数 +1，食物重生")
g = new_game()
hx, hy = g.snake[0]
g.food = (hx + 1, hy)          # 强制把食物放在正前方
ate = g.step()
check("返回 True", ate is True)
check("长度 4", len(g.snake) == 4)
check("分数 1", g.score == 1)
check("新食物不在蛇身", g.food not in set(g.snake))

print("[4] 反向输入被拦截（不会 180 度自撞）")
g = new_game()
g.turn(Direction.LEFT)
g.step()
check("仍向右", g.direction is Direction.RIGHT)
check("存活", g.alive is True)

print("[5] 一帧内连按两次：缓冲队列防止自杀")
g = new_game()
g.turn(Direction.UP)
g.turn(Direction.DOWN)          # 相对 UP 是反向，应被丢弃
g.step()
check("转向成功为 UP", g.direction is Direction.UP)
check("未被 DOWN 覆盖", g.direction is not Direction.DOWN)
check("存活", g.alive is True)

print("[6] 撞墙判定")
g = new_game()
for _ in range(g.cols + 5):
    if not g.alive:
        break
    g.step()
check("撞右墙死亡", g.alive is False)
hx, hy = g.snake[0]
check("头停在边界内", 0 <= hx < g.cols and 0 <= hy < g.rows)

print("[7] 撞自身判定")
g = new_game()
# 造一个足够长的蛇，再转回去撞自己
g.snake = __import__("collections").deque([(5, 5), (4, 5), (3, 5), (3, 6), (4, 6)])
g.direction = Direction.RIGHT
g.food = (0, 0)
g.turn(Direction.DOWN)          # 从 (5,5) 往下走，不撞
g.step()
check("普通转向不判死", g.alive is True)

# 布局：头 (5,5) 向下走，目标格 (5,6) 被身体占据
g2 = new_game()
g2.snake = __import__("collections").deque([(5, 5), (4, 5), (4, 6), (5, 6), (6, 6)])
g2.pending.clear()
g2.direction = Direction.DOWN
g2.food = (0, 0)
g2.step()
check("撞到自身体死亡", g2.alive is False)
check("死亡时蛇不移动，头仍原地", g2.snake[0] == (5, 5))

print("[7b] 追尾不算死：尾巴本帧会移走")
g3 = new_game()
# 头 (5,5) 向右，尾巴 (6,5) 在当前帧会移走，头进入尾巴格是合法的
g3.snake = __import__("collections").deque([(5, 5), (5, 6), (6, 6), (6, 5)])
g3.pending.clear()
g3.direction = Direction.RIGHT
g3.food = (0, 0)
g3.step()
check("撞到将移走的尾巴不判死", g3.alive is True)

print("[8] 加速度")
g = new_game()
d0 = g.delay_ms
g.score = 5
check("分数越高间隔越短", g.delay_ms < d0)
g.score = 9999
check("不小于速度上限", g.delay_ms == MIN_DELAY_MS)
check("初始延迟符合常量", d0 == BASE_DELAY_MS)

print("[9] 死亡后 step 无效")
g = new_game()
g.alive = False
check("返回 False", g.step() is False)

print("[10] 固定种子食物可复现")
a, b = new_game(42), new_game(42)
check("同种子同食物", a.food == b.food)

print()
print(f"结果：{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
