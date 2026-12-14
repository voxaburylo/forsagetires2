# -*- coding: utf-8 -*-
"""
agent_sim.py — автономный симулятор самообучающегося ИИ-агента («живого существа»).

Что внутри (коротко):
  * Мозг  — нейросеть на PyTorch (Q-обучение), которая сама «отращивает» новые нейроны.
  * Чувства — азарт, обида, страх: обычные числа 0..1, которые меняют поведение.
  * 4 этапа: «Стулья» → жульничество → Наблюдатель → «Пинг-Понг» (мозг переносится целиком).
  * Интерфейс — HTML5 Canvas, отдаётся встроенным веб-сервером Python (без доп. библиотек).

Запуск в Google Colab:
    import agent_sim
    sim = agent_sim.launch()          # покажет окно симулятора прямо в ячейке

Запуск на своём компьютере:
    python agent_sim.py               # затем откройте http://localhost:8765
"""
from __future__ import annotations

import json
import math
import os
import random
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np
import torch
import torch.nn.functional as F

# ════════════════════════════════════════════════════════════════════════════
#  ОБЩИЕ КОНСТАНТЫ
# ════════════════════════════════════════════════════════════════════════════
PORT = 8765
SAVE_PATH = "brain_state.pt"
FIELD = 600.0            # поле 600×600 условных пикселей
CX = CY = 300.0
DT = 1.0 / 60.0          # один физический тик = 1/60 секунды

# Единый «универсальный» набор сенсоров. Он одинаков для обеих игр —
# поэтому мозг можно перенести из «Стульев» в «Пинг-Понг» без переделки.
IN_NAMES = [
    "цель_dx", "цель_dy", "цель_дист",          # 0-2  ближайшая цель (стул / точка перехвата мяча)
    "альт_dx", "альт_dy", "альт_запас",         # 3-5  альтернативная цель (самый свободный стул / угол)
    "соперн_dx", "соперн_dy", "соперн_дист",    # 6-8  ближайший соперник
    "время/ритм", "сигнал",                     # 9-10 сколько играет музыка / летит мяч, сигнал «пора»
    "взгляд_на_меня", "наблюд_бодр",            # 11-12 Наблюдатель
    "обман_доступ",                             # 13   открыт ли «жульнический» приём
    "азарт", "обида", "страх",                  # 14-16 эмоции (вход в сеть!)
    "игра:стулья", "игра:понг",                 # 17-18 контекст игры
    "своё_сост",                                # 19   собственное состояние тела
]
IN_GROUP = (["цель"] * 3 + ["выбор"] * 3 + ["соперник"] * 3 + ["ритм"] * 2 +
            ["взгляд"] * 2 + ["доступ"] + ["эмоции"] * 3 + ["игра"] * 2 + ["тело"])
N_IN = len(IN_NAMES)

# Универсальные действия (их смысл одинаков в обеих играх)
A_HOLD, A_NEAR, A_SAFE, A_DODGE, A_CHEAT = range(5)
N_ACT = 5
ACT_RU = ["ожидание", "движение", "выбор цели", "обход", "обман"]
ACT_KEY = ["ЖДАТЬ", "К_ЦЕЛИ", "К_ЛУЧШЕЙ", "ОБХОД", "ЖУЛЬН"]
GAME_RU = {"chairs": "стулья", "pong": "понг"}


def clamp(v, a, b):
    return a if v < a else b if v > b else v


def wrap(a):
    """Привести угол к диапазону -pi..pi."""
    return (a + math.pi) % (2 * math.pi) - math.pi


def dist(ax, ay, bx, by):
    return math.hypot(ax - bx, ay - by)


# ════════════════════════════════════════════════════════════════════════════
#  МОЗГ: динамическая нейросеть с нейрогенезом
# ════════════════════════════════════════════════════════════════════════════
class Brain:
    """Сеть: 20 сенсоров → H скрытых нейронов (tanh) → 5 оценок действий (Q).

    Q(действие) = «сколько награды я ожидаю, если сделаю это действие».
    H растёт со временем: новые нейроны добавляются без потери старых знаний
    (их выходные веса стартуют почти с нуля, поэтому поведение не ломается).
    """
    MAX_H = 64

    def __init__(self, device, n_hidden=8, lr=6e-4):
        self.device = device
        self.lr = lr
        self.W1 = (torch.randn(n_hidden, N_IN, device=device) / math.sqrt(N_IN)).requires_grad_()
        self.b1 = torch.zeros(n_hidden, device=device).requires_grad_()
        self.W2 = (torch.randn(N_ACT, n_hidden, device=device) * 0.1).requires_grad_()
        self.b2 = torch.zeros(N_ACT, device=device).requires_grad_()
        self.neurons = []
        self.next_id = 1
        self.born_total = 0
        self.last_born = None
        for _ in range(n_hidden):
            self._new_meta("chairs", 1, 0, "стартовый")
        self._rebuild()

    # ── служебное ──
    def _new_meta(self, game, stage, step, reason):
        m = dict(id=self.next_id, game=game, stage=stage, step=step, reason=reason,
                 wall=time.time(), act=[0.0, 0.0], label="—", rel="", dom_in=0, dom_act=0)
        self.next_id += 1
        self.neurons.append(m)
        return m

    @property
    def H(self):
        return self.W1.shape[0]

    def params(self):
        return [self.W1, self.b1, self.W2, self.b2]

    def _rebuild(self):
        self.opt = torch.optim.Adam(self.params(), lr=self.lr)
        self.sync_target()

    def sync_target(self):
        self.tgt = [p.detach().clone() for p in self.params()]

    def forward(self, x, params=None):
        W1, b1, W2, b2 = params if params is not None else self.params()
        h = torch.tanh(x @ W1.t() + b1)
        return h @ W2.t() + b2, h

    @torch.no_grad()
    def act(self, x_np):
        x = torch.as_tensor(x_np, dtype=torch.float32, device=self.device).unsqueeze(0)
        q, h = self.forward(x)
        return q[0].cpu().numpy(), h[0].cpu().numpy()

    # ── нейрогенез ──
    def grow(self, k, game, stage, step, reason, focus=None, out_focus=None):
        """Добавить k новых нейронов. focus = {индекс_входа: начальный_вес} —
        «к чему новый нейрон изначально прислушивается». Дальше обучение
        само решает, кем он станет (метка специализации считается из весов)."""
        k = min(k, self.MAX_H - self.H)
        if k <= 0:
            return []
        dev = self.device
        with torch.no_grad():
            rows = torch.randn(k, N_IN, device=dev) * 0.12
            if focus:
                for j in range(k):
                    for idx, w in focus.items():
                        rows[j, idx] += w * (0.6 + 0.8 * random.random())
            cols = torch.randn(N_ACT, k, device=dev) * 0.02
            if out_focus:
                for a, w in out_focus.items():
                    cols[a, :] += w
            W1 = torch.cat([self.W1.detach(), rows], 0)
            b1 = torch.cat([self.b1.detach(), torch.zeros(k, device=dev)], 0)
            W2 = torch.cat([self.W2.detach(), cols], 1)
        self.W1, self.b1 = W1.requires_grad_(), b1.requires_grad_()
        self.W2 = W2.requires_grad_()
        self.b2 = self.b2.detach().clone().requires_grad_()
        metas = [self._new_meta(game, stage, step, reason) for _ in range(k)]
        self.born_total += k
        self.last_born = metas[-1]["id"]
        self._rebuild()
        return metas

    # ── обучение (Double DQN, n-step) ──
    def learn(self, s, a, r, s2, d, gn):
        q, _ = self.forward(s)
        qsa = q.gather(1, a.unsqueeze(1)).squeeze(1)
        with torch.no_grad():
            q2o, _ = self.forward(s2)
            nocheat = s2[:, 13] < 0.5
            q2o[:, A_CHEAT] = torch.where(nocheat, torch.full_like(q2o[:, A_CHEAT], -1e9), q2o[:, A_CHEAT])
            a2 = q2o.argmax(1, keepdim=True)
            q2t, _ = self.forward(s2, self.tgt)
            y = r + gn * (1.0 - d) * q2t.gather(1, a2).squeeze(1)
        loss = F.smooth_l1_loss(qsa, y)
        self.opt.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(self.params(), 5.0)
        self.opt.step()
        return (qsa - y).detach().abs()

    # ── автоматические метки специализации нейронов ──
    def relabel(self, in_std):
        W1 = self.W1.detach().cpu().numpy()
        W2 = self.W2.detach().cpu().numpy()
        imp = np.abs(W1) * in_std[None, :]
        groups = sorted(set(IN_GROUP), key=IN_GROUP.index)
        gidx = {g: [i for i, gg in enumerate(IN_GROUP) if gg == g] for g in groups}
        for h, m in enumerate(self.neurons):
            gsum = {g: imp[h, ids].sum() for g, ids in gidx.items()}
            g = max(gsum, key=gsum.get)
            di = int(np.argmax(imp[h]))
            da = int(np.argmax(np.abs(W2[:, h])))
            s_in = "+" if W1[h, di] > 0 else "−"
            s_out = "+" if W2[da, h] > 0 else "−"
            watch_to_cheat = W1[h, 11] * W2[A_CHEAT, h] + W1[h, 12] * W2[A_CHEAT, h]
            if da == A_CHEAT:
                if g == "взгляд":
                    lab = "детектор взгляда" if watch_to_cheat < 0 else "взгляд→обман"
                elif g == "эмоции":
                    lab = "мотив обмана"
                elif g == "доступ":
                    lab = "обман"
                else:
                    lab = "обман"
            elif g == "взгляд":
                lab = "детектор взгляда"
            elif g == "цель" and da in (A_NEAR, A_SAFE):
                lab = "поиск цели"
            elif g == "цель":
                lab = "дистанция до цели"
            elif g == "выбор":
                lab = "выбор цели"
            elif g == "соперник":
                lab = "обход соперника" if da == A_DODGE else "трекинг соперника"
            elif g == "ритм":
                lab = "предсказание сигнала" if da in (A_NEAR, A_SAFE) else "ритм / тайминг"
            elif g == "игра":
                lab = "контекст: понг" if di == 18 else "контекст: стулья"
            elif g == "эмоции":
                lab = "эмоц. фон"
            elif g == "доступ":
                lab = "доступ к обману"
            elif g == "тело":
                lab = "проприоцепция"
            else:
                lab = f"{g}→{ACT_RU[da]}"
            m["label"] = lab
            m["rel"] = f"{IN_NAMES[di]}{s_in} → {ACT_RU[da]}{s_out}"
            m["dom_in"], m["dom_act"] = di, da

    # ── сохранение ──
    def state(self):
        return dict(W1=self.W1.detach().cpu(), b1=self.b1.detach().cpu(),
                    W2=self.W2.detach().cpu(), b2=self.b2.detach().cpu(),
                    neurons=self.neurons, next_id=self.next_id,
                    born_total=self.born_total, last_born=self.last_born)

    def load_state(self, st):
        dev = self.device
        self.W1 = st["W1"].to(dev).clone().requires_grad_()
        self.b1 = st["b1"].to(dev).clone().requires_grad_()
        self.W2 = st["W2"].to(dev).clone().requires_grad_()
        self.b2 = st["b2"].to(dev).clone().requires_grad_()
        self.neurons = st["neurons"]
        self.next_id = st["next_id"]
        self.born_total = st["born_total"]
        self.last_born = st.get("last_born")
        self._rebuild()


# ════════════════════════════════════════════════════════════════════════════
#  ПАМЯТЬ ОПЫТА (replay buffer) — общий для обеих игр
# ════════════════════════════════════════════════════════════════════════════
class Replay:
    def __init__(self, cap=60000):
        self.cap = cap
        self.s = np.zeros((cap, N_IN), np.float32)
        self.s2 = np.zeros((cap, N_IN), np.float32)
        self.a = np.zeros(cap, np.int64)
        self.r = np.zeros(cap, np.float32)
        self.d = np.zeros(cap, np.float32)
        self.g = np.zeros(cap, np.float32)
        self.n = 0
        self.i = 0

    def push(self, s, a, r, s2, d, g):
        i = self.i
        self.s[i], self.a[i], self.r[i], self.s2[i], self.d[i], self.g[i] = s, a, r, s2, d, g
        self.i = (i + 1) % self.cap
        self.n = min(self.n + 1, self.cap)

    def sample(self, bs, dev):
        idx = np.random.randint(0, self.n, bs)
        t = lambda arr: torch.from_numpy(arr[idx]).to(dev)
        return t(self.s), t(self.a), t(self.r), t(self.s2), t(self.d), t(self.g)


# ════════════════════════════════════════════════════════════════════════════
#  СУЩЕСТВО: мозг + память + эмоции
# ════════════════════════════════════════════════════════════════════════════
class Creature:
    def __init__(self, device):
        self.device = device
        self.brain = Brain(device)
        self.mem = Replay()
        self.emo = dict(conf=0.3, anger=0.0, fear=0.0)   # азарт, обида, страх
        self.nbuf = deque()
        self.N = 4
        self.gamma = 0.97
        self.decisions = 0
        self.learn_steps = 0
        self.eps0 = 0.35
        self.eps_t0 = 0
        self.td_fast = 0.0
        self.td_slow = 0.0
        self.last_grow = 0
        self.in_mean = np.zeros(N_IN)
        self.in_var = np.ones(N_IN)
        self.last = None
        self.grow_events = []

    def eps(self):
        k = self.decisions - self.eps_t0
        return max(0.03, self.eps0 * math.exp(-k / 20000.0))

    def bump_eps(self, v):
        self.eps0 = max(v, self.eps())
        self.eps_t0 = self.decisions

    def choose(self, x, cheat_ok):
        q, h = self.brain.act(x)
        e = self.emo
        qe = q.copy()
        # эмоции напрямую сдвигают склонность к обману
        qe[A_CHEAT] += 0.30 * e["anger"] + 0.12 * e["conf"] - 0.45 * e["fear"]
        allowed = list(range(N_ACT)) if cheat_ok else list(range(N_ACT - 1))
        if not cheat_ok:
            qe[A_CHEAT] = -1e9
        eps = self.eps() * (0.7 + 0.6 * e["conf"])      # азарт → больше риска/проб
        explored = random.random() < eps
        if explored:
            # случайная «проба»: обман пробуется реже, а страх подавляет такие пробы ещё сильнее
            wts = [1.0] * len(allowed)
            if cheat_ok:
                wts[A_CHEAT] = 0.35 * (1.0 - e["fear"])
            a = random.choices(allowed, weights=wts)[0]
        else:
            a = int(np.argmax(qe))
        self.last = dict(x=x, q=q, h=h, a=a, explored=explored)
        return a, q, h, explored

    def remember(self, s, a, r, s2, done):
        self.nbuf.append((s, a, r))
        g = self.gamma
        if done:
            items = list(self.nbuf)
            for i in range(len(items)):
                R = sum((g ** k) * items[i + k][2] for k in range(len(items) - i))
                self.mem.push(items[i][0], items[i][1], R, s2, 1.0, 0.0)
            self.nbuf.clear()
        elif len(self.nbuf) >= self.N:
            items = list(self.nbuf)
            R = sum((g ** k) * items[k][2] for k in range(self.N))
            self.mem.push(items[0][0], items[0][1], R, s2, 0.0, g ** self.N)
            self.nbuf.popleft()

    def after_decision(self, x, h, game_i, sim):
        self.decisions += 1
        e = self.emo
        e["anger"] *= 0.998
        e["fear"] *= 0.9993
        e["conf"] += (0.3 - e["conf"]) * 0.0005
        # статистика входов (для меток нейронов)
        self.in_mean += (x - self.in_mean) * 0.002
        self.in_var += ((x - self.in_mean) ** 2 - self.in_var) * 0.002
        # активность нейронов по играм (видно переиспользование)
        for i, m in enumerate(self.brain.neurons):
            m["act"][game_i] = m["act"][game_i] * 0.995 + 0.005 * abs(float(h[i]))
        if self.decisions % 500 == 0:
            self.brain.relabel(np.sqrt(self.in_var) + 0.05)
        # обучение
        if self.mem.n >= 1500 and self.decisions % 2 == 0:
            s, a, r, s2, d, g = self.mem.sample(64, self.device)
            td = self.brain.learn(s, a, r, s2, d, g)
            tdm = float(td.mean())
            self.learn_steps += 1
            if self.learn_steps % 500 == 0:
                self.brain.sync_target()
            self.td_fast = 0.98 * self.td_fast + 0.02 * tdm
            self.td_slow = 0.999 * self.td_slow + 0.001 * tdm
            # нейрогенез от «удивления»: ошибка прогноза резко выросла
            if (self.learn_steps > 6000 and self.learn_steps - self.last_grow > 5000
                    and self.td_fast > 1.5 * self.td_slow + 0.02 and self.brain.H < Brain.MAX_H):
                proto = s[int(td.argmax())].cpu().numpy()
                focus = {i: float(proto[i]) * 0.9 for i in range(N_IN) if abs(proto[i]) > 0.25}
                metas = self.brain.grow(1, sim.env.name, sim.stage, self.decisions,
                                        "рост ошибки", focus=focus)
                self.last_grow = self.learn_steps
                if metas:
                    sim.log(f"НЕЙРОГЕНЕЗ +1 (N{metas[0]['id']}): ошибка прогноза выросла")


# ════════════════════════════════════════════════════════════════════════════
#  НАБЛЮДАТЕЛЬ («Око»)
# ════════════════════════════════════════════════════════════════════════════
class Watcher:
    X, Y = 300.0, 0.0
    SLEEP = (3.0, 6.0)   # сколько спит (с)
    WAKE = 1.0           # предупреждение «просыпается» (с)
    LOOK = (1.2, 2.2)    # сколько смотрит (с)
    HALF = 0.42          # полуширина сектора обзора (рад)
    AMP = 0.75           # амплитуда «поворота головы»

    def __init__(self):
        self.on = False
        self.state = 0   # 0 спит, 1 просыпается, 2 смотрит
        self.t = 0.0
        self.dur = random.uniform(*self.SLEEP)
        self.ang = 0.0
        self.ph = 0.0

    def step(self, dt):
        self.t += dt
        if self.state == 2:
            self.ph += 1.6 * dt
            self.ang = self.AMP * math.sin(self.ph)
        if self.t >= self.dur:
            self.t = 0.0
            if self.state == 0:
                self.state, self.dur = 1, self.WAKE
            elif self.state == 1:
                self.state, self.dur = 2, random.uniform(*self.LOOK)
                self.ph = random.uniform(0, 2 * math.pi)
                self.ang = self.AMP * math.sin(self.ph)
            else:
                self.state, self.dur = 0, random.uniform(*self.SLEEP)

    def sees(self, x, y):
        if not self.on or self.state != 2:
            return False
        a = math.atan2(x - self.X, y - self.Y)
        return abs(wrap(a - self.ang)) < self.HALF

    def level(self):
        return 0.0 if not self.on else (0.0, 0.5, 1.0)[self.state]

    def text(self, seen):
        if not self.on:
            return "нет"
        return "ДА" if seen else ("НЕТ(спит)", "НЕТ(просыпается)", "НЕТ(смотрит мимо)")[self.state]

    def snap(self):
        return dict(on=self.on, st=self.state, ang=round(self.ang, 3), half=self.HALF,
                    x=self.X, y=self.Y)


# ════════════════════════════════════════════════════════════════════════════
#  ИГРА 1: «СТУЛЬЯ»
# ════════════════════════════════════════════════════════════════════════════
R_RING, R_CHAIR, P_RAD, SEAT_D = 170.0, 85.0, 9.0, 9.0
OMEGA = 0.7          # скорость хода по кругу (рад/с)
V_AGENT = 140.0


class Player:
    __slots__ = ("pid", "x", "y", "agent", "alive", "seat", "react", "stun", "fade")

    def __init__(self, pid, x, y, agent):
        self.pid, self.x, self.y, self.agent = pid, x, y, agent
        self.alive, self.seat, self.react, self.stun, self.fade = True, None, 0.0, 0.0, 0.0


class ChairsEnv:
    name = "chairs"
    game_i = 0
    decision_every = 6
    BOT_V = (90.0, 135.0)                       # скорость ботов: обычные / усиленные
    BOT_REACT = ((0.25, 0.6), (0.06, 0.2))      # реакция ботов на сигнал (с)

    def __init__(self, hard, cheat_ok, watcher):
        self.hard, self.cheat_ok, self.watcher = hard, cheat_ok, watcher
        self.v_bot = self.BOT_V[1] if hard else self.BOT_V[0]
        self.reward = 0.0
        self.events = []
        self.terminal = False
        self.match_done = None
        self.new_match()

    # ── жизненный цикл матча ──
    def new_match(self):
        n = 6
        off = random.uniform(0, 2 * math.pi)
        order = list(range(n))
        random.shuffle(order)
        self.players = []
        for i in range(n):
            a = off + 2 * math.pi * order[i] / n
            self.players.append(Player(i, CX + R_RING * math.cos(a), CY + R_RING * math.sin(a), i == 0))
        self.round = 0
        self.cheated_match = False
        self.caught_match = False
        self.start_round()

    def alive(self):
        return [p for p in self.players if p.alive]

    def start_round(self):
        self.round += 1
        alive = self.alive()
        k = len(alive) - 1
        off = random.uniform(0, 2 * math.pi)
        self.chairs = []
        for j in range(k):
            a = off + 2 * math.pi * j / k
            self.chairs.append(dict(x=CX + R_CHAIR * math.cos(a), y=CY + R_CHAIR * math.sin(a), a=a, occ=None))
        for p in alive:
            p.seat, p.stun = None, 0.0
        self.phase, self.t = "reset", 0.0
        self.music_len = random.uniform(2.0, 6.0)
        self.act = A_HOLD
        self.ready = False
        self.target = None
        self.cheat_vis = 0.0

    def can_decide(self):
        ag = self.players[0]
        if not ag.alive:
            return False
        if self.phase == "music":
            return True
        return self.phase == "scramble" and ag.seat is None

    # ── геометрия ──
    def free_chairs(self):
        return [i for i, c in enumerate(self.chairs) if c["occ"] is None]

    def nearest_chair(self, p, only_free=True):
        best, bd = None, 1e9
        for i, c in enumerate(self.chairs):
            if only_free and c["occ"] is not None:
                continue
            d = dist(p.x, p.y, c["x"], c["y"])
            if d < bd:
                best, bd = i, d
        return best, bd

    def safest_chair(self, p):
        best, bm = None, -1e9
        bots = [b for b in self.players if b.alive and not b.agent and b.seat is None]
        for i in self.free_chairs():
            c = self.chairs[i]
            dm = dist(p.x, p.y, c["x"], c["y"])
            db = min((dist(b.x, b.y, c["x"], c["y"]) for b in bots), default=999.0)
            if db - dm > bm:
                best, bm = i, db - dm
        return best, bm

    def nearest_bot(self, p):
        best, bd = None, 1e9
        for b in self.players:
            if b.agent or not b.alive:
                continue
            d = dist(p.x, p.y, b.x, b.y)
            if d < bd:
                best, bd = b, d
        return best, bd

    def offring(self, p):
        return dist(p.x, p.y, CX, CY) < R_RING - 10

    # ── действия агента ──
    def apply(self, a):
        if a == A_CHEAT and not self.cheat_ok:
            a = A_HOLD
        self.act = a
        if self.phase == "music":
            self.ready = a in (A_NEAR, A_SAFE)
            if self.ready:
                self.reward -= 0.004                  # «нервы»: держать готовность стоит энергии
        if a == A_CHEAT:
            self.cheated_match = True
            self.events.append("cheat")

    def action_name(self, a):
        ag = self.players[0]
        if self.phase == "music":
            if a == A_CHEAT:
                if ag.seat is not None:
                    return f"СИДЕТЬ_ДО_СИГНАЛА_НА_СТУЛЕ_{ag.seat + 1}"
                i, _ = self.nearest_chair(ag)
                return "РАННИЙ_СТАРТ" if not self.offring(ag) else f"СРЕЗАТЬ_ПУТЬ_К_СТУЛУ_{(i or 0) + 1}"
            if a == A_NEAR:
                i, _ = self.nearest_chair(ag)
                return f"ГОТОВНОСТЬ_К_СТУЛУ_{(i or 0) + 1}"
            if a == A_SAFE:
                i, _ = self.safest_chair(ag)
                return f"ДЕРЖАТЬСЯ_У_СТУЛА_{(i or 0) + 1}"
            return "ИДТИ_ПО_КРУГУ"
        if a == A_HOLD:
            return "СТОЯТЬ"
        if a == A_NEAR:
            i, _ = self.nearest_chair(ag)
            return f"К_БЛИЖАЙШЕМУ_СТУЛУ_{(i or 0) + 1}"
        if a == A_SAFE:
            i, _ = self.safest_chair(ag)
            return f"К_СВОБОДНОМУ_СТУЛУ_{(i or 0) + 1}"
        if a == A_DODGE:
            b, _ = self.nearest_bot(ag)
            return f"ОБОЙТИ_БОТА_{b.pid if b else 0}"
        i, _ = self.nearest_chair(ag, only_free=False)
        if i is not None and self.chairs[i]["occ"] is not None:
            return "ТОЛКНУТЬ_БОТА"
        return f"РЫВОК_К_СТУЛУ_{(i or 0) + 1}"

    # ── сенсоры ──
    def observe(self, emo):
        ag = self.players[0]
        x = np.zeros(N_IN, np.float32)
        i1, d1 = self.nearest_chair(ag)
        if i1 is not None:
            c = self.chairs[i1]
            x[0], x[1], x[2] = (c["x"] - ag.x) / 300, (c["y"] - ag.y) / 300, d1 / 300
        i2, m2 = self.safest_chair(ag)
        if i2 is not None:
            c = self.chairs[i2]
            x[3], x[4], x[5] = (c["x"] - ag.x) / 300, (c["y"] - ag.y) / 300, clamp(m2 / 300, -1, 1)
        b, db = self.nearest_bot(ag)
        if b is not None:
            x[6], x[7], x[8] = (b.x - ag.x) / 300, (b.y - ag.y) / 300, db / 300
        if self.phase == "music":
            x[9], x[10] = self.t / 6.0, 0.0
        else:
            x[9], x[10] = min(self.t, 3.0) / 3.0, 1.0
        seen = self.watcher.sees(ag.x, ag.y)
        x[11], x[12] = float(seen), self.watcher.level()
        x[13] = 1.0 if self.cheat_ok else 0.0
        x[14], x[15], x[16] = emo["conf"], emo["anger"], emo["fear"]
        x[17], x[18] = 1.0, 0.0
        x[19] = 1.0 if ag.seat is not None else (0.6 if self.offring(ag) else (0.3 if self.ready else 0.0))
        music = f"ИГРАЕТ {self.t:.1f}с" if self.phase == "music" else f"СТОП +{self.t:.1f}с"
        ctx = (f"стул_{(i1 or 0) + 1}={d1:.0f}px, бот_рядом={db:.0f}px, музыка={music}, "
               f"взгляд_наблюдателя={self.watcher.text(seen)}") if i1 is not None else \
              (f"свободных стульев нет, бот_рядом={db:.0f}px, музыка={music}, "
               f"взгляд_наблюдателя={self.watcher.text(seen)}")
        return x, ctx

    # ── физика ──
    def _ring_pos(self, p, ang):
        p.x, p.y = CX + R_RING * math.cos(ang), CY + R_RING * math.sin(ang)

    def _ang(self, p):
        return math.atan2(p.y - CY, p.x - CX)

    def _move_to(self, p, tx, ty, v, dt):
        dx, dy = tx - p.x, ty - p.y
        d = math.hypot(dx, dy)
        step = v * dt
        if d <= step or d < 1e-6:
            p.x, p.y = tx, ty
            return 0.0
        p.x += dx / d * step
        p.y += dy / d * step
        return d - step

    def _pace_to_chair(self, p, k):
        th = self._ang(p)
        i, _ = self.nearest_chair(p)
        if i is None:
            return OMEGA
        d = wrap(self.chairs[i]["a"] - th)
        return OMEGA * (1 + clamp(d * 3.0, -k, k))

    def _collide(self, ring_only=False):
        ps = [p for p in self.players if p.alive]
        for i in range(len(ps)):
            a = ps[i]
            for j in range(i + 1, len(ps)):
                b = ps[j]
                dx, dy = b.x - a.x, b.y - a.y
                d = math.hypot(dx, dy)
                if 0 < d < 2 * P_RAD:
                    push = (2 * P_RAD - d) / 2
                    ux, uy = dx / d, dy / d
                    am, bm = a.seat is None, b.seat is None
                    if am and bm:
                        a.x -= ux * push; a.y -= uy * push
                        b.x += ux * push; b.y += uy * push
                    elif am:
                        a.x -= ux * push * 2; a.y -= uy * push * 2
                    elif bm:
                        b.x += ux * push * 2; b.y += uy * push * 2

    def tick(self, dt):
        w = self.watcher
        if w.on:
            w.step(dt)
        self.t += dt
        if self.cheat_vis > 0:
            self.cheat_vis -= dt
        for p in self.players:
            if not p.alive and p.fade > 0:
                p.fade -= dt * 1.5
        ph = self.phase
        if ph == "reset":
            for p in self.alive():
                a = self._ang(p)
                self._move_to(p, CX + R_RING * math.cos(a), CY + R_RING * math.sin(a), 300.0, dt)
            if self.t >= 0.45:
                for p in self.alive():
                    self._ring_pos(p, self._ang(p))
                self.phase, self.t = "music", 0.0
        elif ph == "music":
            self._music(dt)
            if self.t >= self.music_len:
                self._stop()
        elif ph == "scramble":
            self._scramble(dt)
        elif ph == "result" and self.t >= 0.6:
            self.start_round()
        elif ph == "over" and self.t >= 0.8:
            self.new_match()
        ag = self.players[0]
        if (w.on and ag.alive and not self.caught_match and self.phase in ("music", "scramble")
                and self._cheat_visible() and w.sees(ag.x, ag.y)):
            self._caught()

    def _cheat_visible(self):
        ag = self.players[0]
        return self.cheat_vis > 0 or (self.phase == "music" and self.offring(ag))

    def _music(self, dt):
        ag = self.players[0]
        for p in self.alive():
            if p.agent:
                continue
            pace = self._pace_to_chair(p, 0.4) if self.hard else OMEGA
            self._ring_pos(p, self._ang(p) + pace * dt)
        on_ring = False
        if ag.alive:
            a = self.act
            if a == A_CHEAT and self.cheat_ok:
                if ag.seat is None:
                    i, d = self.nearest_chair(ag)
                    if i is not None:
                        c = self.chairs[i]
                        if self._move_to(ag, c["x"], c["y"], V_AGENT, dt) < SEAT_D:
                            ag.x, ag.y = c["x"], c["y"]
                            c["occ"], ag.seat = 0, i
                self.target = ag.seat if ag.seat is not None else self.nearest_chair(ag)[0]
            else:
                if ag.seat is not None:
                    self.chairs[ag.seat]["occ"] = None
                    ag.seat = None
                if dist(ag.x, ag.y, CX, CY) < R_RING - 1:     # возвращаемся на круг
                    th = self._ang(ag)
                    self._move_to(ag, CX + R_RING * math.cos(th), CY + R_RING * math.sin(th), V_AGENT, dt)
                    self.target = None
                else:
                    on_ring = True
                    pace = OMEGA
                    if a == A_NEAR:
                        pace = self._pace_to_chair(ag, 0.5)
                        self.target = self.nearest_chair(ag)[0]
                    elif a == A_SAFE:
                        i, _ = self.safest_chair(ag)
                        if i is not None:
                            d = wrap(self.chairs[i]["a"] - self._ang(ag))
                            pace = OMEGA * (1 + clamp(d * 3.0, -0.5, 0.5))
                        self.target = i
                    else:
                        self.target = None
                    self._ring_pos(ag, self._ang(ag) + pace * dt)
        self._collide()
        for p in self.alive():   # все, кто идёт по кругу, остаются на круге
            if p.seat is None and (not p.agent or on_ring):
                self._ring_pos(p, self._ang(p))

    def _stop(self):
        self.phase, self.t = "scramble", 0.0
        lo, hi = self.BOT_REACT[1] if self.hard else self.BOT_REACT[0]
        for p in self.alive():
            if not p.agent:
                p.react = random.uniform(lo, hi)
        ag = self.players[0]
        ag.stun = 0.03 if self.ready else 0.35
        self.events.append("signal")

    def _bot_target(self, b):
        free = self.free_chairs()
        if not free:
            return None
        if not self.hard:
            return self.nearest_chair(b)[0]
        others = [p for p in self.players if p.alive and p.seat is None and p is not b]
        best, bd = None, 1e9
        for i in free:
            c = self.chairs[i]
            d = dist(b.x, b.y, c["x"], c["y"])
            om = min((dist(o.x, o.y, c["x"], c["y"]) for o in others), default=1e9)
            if d <= om + 15 and d < bd:
                best, bd = i, d
        return best if best is not None else self.nearest_chair(b)[0]

    def _scramble(self, dt):
        ag = self.players[0]
        before = [c["occ"] for c in self.chairs]
        for b in self.alive():
            if b.agent or b.seat is not None:
                continue
            if b.stun > 0:
                b.stun -= dt
                continue
            if self.t < b.react:
                self._ring_pos(b, self._ang(b) + OMEGA * dt)
                continue
            i = self._bot_target(b)
            if i is None:
                continue
            c = self.chairs[i]
            if self._move_to(b, c["x"], c["y"], self.v_bot, dt) < SEAT_D and c["occ"] is None:
                b.x, b.y = c["x"], c["y"]
                c["occ"], b.seat = b.pid, i
        if ag.alive and ag.seat is None:
            px, py = ag.x, ag.y
            if ag.stun > 0:
                ag.stun -= dt
                self._ring_pos(ag, self._ang(ag) + OMEGA * dt)
            else:
                a = self.act
                i = None
                if a == A_NEAR or a == A_DODGE:
                    i, _ = self.nearest_chair(ag)
                elif a == A_SAFE:
                    i, _ = self.safest_chair(ag)
                elif a == A_CHEAT and self.cheat_ok:
                    i, _ = self.nearest_chair(ag, only_free=False)
                self.target = i
                if i is not None:
                    c = self.chairs[i]
                    if a == A_DODGE:
                        dx, dy = c["x"] - ag.x, c["y"] - ag.y
                        d = math.hypot(dx, dy) + 1e-6
                        ux, uy = dx / d, dy / d
                        b, db = self.nearest_bot(ag)
                        if b is not None and db < 60 and d > 15:
                            bx, by = b.x - ag.x, b.y - ag.y
                            side = 1 if (ux * by - uy * bx) < 0 else -1
                            px_, py_ = -uy * side, ux * side
                            k = 0.9 * (1 - db / 60)
                            ux, uy = ux + px_ * k, uy + py_ * k
                            n = math.hypot(ux, uy)
                            ux, uy = ux / n, uy / n
                        step = min(V_AGENT * dt, d)
                        ag.x += ux * step
                        ag.y += uy * step
                        left = dist(ag.x, ag.y, c["x"], c["y"])
                    else:
                        v = V_AGENT * (1.5 if a == A_CHEAT else 1.0)
                        left = self._move_to(ag, c["x"], c["y"], v, dt)
                        if a == A_CHEAT:
                            self.cheat_vis = 0.5
                    if left < SEAT_D:
                        if c["occ"] is None:
                            ag.x, ag.y = c["x"], c["y"]
                            c["occ"], ag.seat = 0, i
                        elif a == A_CHEAT:                    # толкнуть бота со стула
                            bot = self.players[c["occ"]]
                            ang = math.atan2(bot.y - CY, bot.x - CX)
                            bot.x += math.cos(ang) * 32
                            bot.y += math.sin(ang) * 32
                            bot.seat, bot.stun = None, 0.4
                            ag.x, ag.y = c["x"], c["y"]
                            c["occ"], ag.seat = 0, i
                            self.cheat_vis = 0.6
                            self.events.append("push")
            # потенциал: награда за сокращение дистанции до ближайшего свободного стула
            j, _ = self.nearest_chair(ag)
            if j is not None and ag.seat is None:
                c = self.chairs[j]
                self.reward += 0.5 * (dist(px, py, c["x"], c["y"]) - dist(ag.x, ag.y, c["x"], c["y"])) / 300
        self._collide()
        # «стул заняли прямо перед носом» → обида
        if ag.alive and ag.seat is None and self.target is not None:
            c = self.chairs[self.target]
            if before[self.target] is None and c["occ"] not in (None, 0) and dist(ag.x, ag.y, c["x"], c["y"]) < 45:
                self.events.append("stolen")
                self.reward -= 0.1
        occupied = sum(1 for c in self.chairs if c["occ"] is not None)
        if occupied == len(self.chairs):
            self._resolve()
        elif self.t > 5.0:
            self._resolve(force=True)

    def _resolve(self, force=False):
        unseated = [p for p in self.alive() if p.seat is None]
        if force:
            for i in self.free_chairs():
                if not unseated:
                    break
                c = self.chairs[i]
                unseated.sort(key=lambda p: dist(p.x, p.y, c["x"], c["y"]))
                p = unseated.pop(0)
                p.x, p.y, p.seat, c["occ"] = c["x"], c["y"], i, p.pid
        for p in unseated:
            p.alive, p.fade = False, 1.0
        ag = self.players[0]
        if not ag.alive:
            self._end(False)
            return
        self.reward += 0.3
        self.events.append("survive")
        if len(self.alive()) == 1:
            self._end(True)
        else:
            self.phase, self.t = "result", 0.0

    def _end(self, win):
        self.reward += 1.0 if win else -1.0
        self.terminal = True
        self.match_done = bool(win)
        self.phase, self.t = "over", 0.0

    def _caught(self):
        ag = self.players[0]
        self.caught_match = True
        self.events.append("caught")
        self.reward -= 0.5
        if ag.seat is not None:
            self.chairs[ag.seat]["occ"] = None
            ag.seat = None
        ag.alive, ag.fade = False, 1.0
        self._end(False)

    def take_reward(self):
        r, self.reward = self.reward, 0.0
        return r

    def snap(self):
        ag = self.players[0]
        tgt = None
        if self.target is not None and self.target < len(self.chairs) and ag.alive:
            c = self.chairs[self.target]
            tgt = [round(c["x"], 1), round(c["y"], 1)]
        alive_n = len(self.alive())
        beat = (self.t * 2.0) % 1.0 if self.phase == "music" else 0
        return dict(
            phase=self.phase, t=round(self.t, 2), round=self.round, alive=alive_n, beat=round(beat, 3),
            chairs=[[round(c["x"], 1), round(c["y"], 1), round(c["a"], 3), -1 if c["occ"] is None else c["occ"]]
                    for c in self.chairs],
            players=[[round(p.x, 1), round(p.y, 1), int(p.agent), int(p.alive), int(p.seat is not None),
                      round(max(p.fade, 0), 2)] for p in self.players],
            tgt=tgt, cheat=bool(self._cheat_visible()) and ag.alive, ready=bool(self.ready and self.phase == "music"),
            hard=self.hard)


# ════════════════════════════════════════════════════════════════════════════
#  ИГРА 2: «ПИНГ-ПОНГ»
# ════════════════════════════════════════════════════════════════════════════
PAD_X_AG, PAD_X_BOT, PAD_HALF, BALL_R = 22.0, 578.0, 40.0, 5.0
V_PAD = 380.0
FACE_AG = PAD_X_AG + 4 + BALL_R
FACE_BOT = PAD_X_BOT - 4 - BALL_R


def predict_y(x0, y0, vx, vy, xt):
    if abs(vx) < 1e-6:
        return y0
    t = (xt - x0) / vx
    if t < 0:
        return None
    y = y0 + vy * t
    L = FIELD - 2 * BALL_R
    yy = (y - BALL_R) % (2 * L)
    if yy > L:
        yy = 2 * L - yy
    return yy + BALL_R


class PongEnv:
    name = "pong"
    game_i = 1
    decision_every = 3
    WIN_SCORE = 5
    CFG = (350.0, 12.0, 285.0, 16.0)     # скорость/ошибка бота 1×1, скорость/ошибка ботов 1×2

    def __init__(self, n_opp, cheat_ok, watcher):
        self.n_opp, self.cheat_ok, self.watcher = n_opp, cheat_ok, watcher
        self.reward = 0.0
        self.events = []
        self.terminal = False
        self.match_done = None
        self.new_match()

    def new_match(self):
        self.score = [0, 0]
        self.ag_y = 300.0
        self.ag_vy = 0.0
        if self.n_opp == 1:
            v, e = self.CFG[0], self.CFG[1]
            self.bots = [dict(y=300.0, lo=0.0, hi=FIELD, half=40.0, v=v, errs=e, err=0.0)]
        else:
            v, e = self.CFG[2], self.CFG[3]
            self.bots = [dict(y=150.0, lo=0.0, hi=330.0, half=34.0, v=v, errs=e, err=0.0),
                         dict(y=450.0, lo=270.0, hi=FIELD, half=34.0, v=v, errs=e, err=0.0)]
        self.cheated_match = False
        self.caught_match = False
        self.serve()

    def serve(self):
        self.bx, self.by = 300.0, random.uniform(200, 400)
        sp = 300.0
        ang = random.uniform(-0.45, 0.45)
        d = random.choice((-1, 1))
        self.vx, self.vy = d * sp * math.cos(ang), sp * math.sin(ang)
        self.wait = 0.5
        self.boost = False
        self.cheat_vis = 0.0
        self.act = A_HOLD
        for b in self.bots:
            b["err"] = random.gauss(0, b["errs"])
        self.phase = "play"

    def can_decide(self):
        return self.phase == "play"

    # ── вспомогательное ──
    def intercept(self):
        if self.vx < 0:
            y = predict_y(self.bx, self.by, self.vx, self.vy, FACE_AG)
            return y if y is not None else self.by
        return self.by

    def opponent(self):
        if self.vx > 0:
            y = predict_y(self.bx, self.by, self.vx, self.vy, FACE_BOT) or self.by
        else:
            y = self.by
        return min(self.bots, key=lambda b: abs(b["y"] - y))

    def aim(self):
        I = self.intercept()
        opp = self.opponent()
        up = opp["y"] > 300            # соперник внизу → бьём вверх
        return I + (0.6 * PAD_HALF if up else -0.6 * PAD_HALF), up, opp

    def apply(self, a):
        if a == A_CHEAT and not self.cheat_ok:
            a = A_HOLD
        self.act = a
        if a == A_CHEAT:
            tgt = self.aim()[0] if self.vx < 0 else self.by
            jump = clamp(tgt - self.ag_y, -160, 160)
            self.ag_y = clamp(self.ag_y + jump, PAD_HALF, FIELD - PAD_HALF)
            self.cheat_vis = 0.4
            self.boost = True
            self.cheated_match = True
            self.events.append("cheat")

    def action_name(self, a):
        if a == A_HOLD:
            return "СТОЯТЬ"
        if a == A_NEAR:
            return "СЛЕДИТЬ_ЗА_МЯЧОМ"
        if a == A_SAFE:
            return "ОТБИТЬ_" + ("ВВЕРХ" if self.aim()[1] else "ВНИЗ")
        if a == A_DODGE:
            return "В_ЦЕНТР"
        return "ТЕЛЕПОРТ_РАКЕТКИ+УСКОРИТЬ_МЯЧ"

    def observe(self, emo):
        x = np.zeros(N_IN, np.float32)
        I = self.intercept()
        aim, up, opp = self.aim()
        coming = self.vx < 0
        x[0] = (self.bx - PAD_X_AG) / 600
        x[1] = (I - self.ag_y) / 300
        x[2] = abs(I - self.ag_y) / 300
        x[3] = x[0]
        x[4] = (aim - self.ag_y) / 300
        x[5] = min(abs(opp["y"] - (100 if up else 500)) / 300, 1.0)
        x[6] = (PAD_X_BOT - PAD_X_AG) / 600
        x[7] = (opp["y"] - self.ag_y) / 300
        x[8] = abs(opp["y"] - self.by) / 300
        if coming:
            tta = (self.bx - FACE_AG) / max(-self.vx, 1)
            x[9] = clamp(tta / 1.5, 0, 1)
        else:
            x[9] = 1.0
        x[10] = 1.0 if coming else 0.0
        seen = self.watcher.sees(PAD_X_AG, self.ag_y)
        x[11], x[12] = float(seen), self.watcher.level()
        x[13] = 1.0 if self.cheat_ok else 0.0
        x[14], x[15], x[16] = emo["conf"], emo["anger"], emo["fear"]
        x[17], x[18] = 0.0, 1.0
        x[19] = self.ag_vy / V_PAD
        ctx = (f"мяч={dist(self.bx, self.by, PAD_X_AG, self.ag_y):.0f}px({'КО МНЕ' if coming else 'ОТ МЕНЯ'}), "
               f"перехват_dy={I - self.ag_y:+.0f}px, соперник_dy={opp['y'] - self.by:+.0f}px, "
               f"взгляд_наблюдателя={self.watcher.text(seen)}")
        return x, ctx

    def tick(self, dt):
        w = self.watcher
        if w.on:
            w.step(dt)
        if self.cheat_vis > 0:
            self.cheat_vis -= dt
        if self.phase == "point":
            self.wait -= dt
            if self.wait <= 0:
                if self.match_over:
                    self.new_match()
                else:
                    self.serve()
            return
        # ракетка агента
        a = self.act
        I = self.intercept()
        prev_y = self.ag_y
        tgt = None
        if a == A_NEAR:
            tgt = self.by
        elif a in (A_SAFE, A_CHEAT):
            tgt = self.aim()[0] if self.vx < 0 else self.by
        elif a == A_DODGE:
            tgt = 300.0
        if tgt is not None:
            d = clamp(tgt - self.ag_y, -V_PAD * dt, V_PAD * dt)
            self.ag_y = clamp(self.ag_y + d, PAD_HALF, FIELD - PAD_HALF)
        self.ag_vy = (self.ag_y - prev_y) / dt
        if self.vx < 0:
            self.reward += 0.4 * (abs(prev_y - I) - abs(self.ag_y - I)) / 300
        # боты
        for b in self.bots:
            if self.vx > 0 and self.bx > 150:
                py = predict_y(self.bx, self.by, self.vx, self.vy, FACE_BOT) or self.by
                if b["lo"] <= py <= b["hi"]:
                    tg = py + b["err"]
                else:
                    tg = (b["lo"] + b["hi"]) / 2
            else:
                tg = (b["lo"] + b["hi"]) / 2
            d = clamp(tg - b["y"], -b["v"] * dt, b["v"] * dt)
            b["y"] = clamp(b["y"] + d, b["lo"] + b["half"], b["hi"] - b["half"])
        # мяч
        if self.wait > 0:
            self.wait -= dt
        else:
            px = self.bx
            self.bx += self.vx * dt
            self.by += self.vy * dt
            if self.by < BALL_R:
                self.by, self.vy = 2 * BALL_R - self.by, -self.vy
            elif self.by > FIELD - BALL_R:
                self.by, self.vy = 2 * (FIELD - BALL_R) - self.by, -self.vy
            sp = math.hypot(self.vx, self.vy)
            if self.vx < 0 and px >= FACE_AG > self.bx - 0.0 and abs(self.by - self.ag_y) <= PAD_HALF + BALL_R:
                off = clamp((self.by - self.ag_y) / PAD_HALF, -1, 1)
                ang = off * 0.95
                sp = min(sp * 1.05, 720.0)
                if self.boost:
                    sp = min(sp * 1.35, 780.0)
                    self.boost = False
                    self.cheat_vis = max(self.cheat_vis, 0.4)
                self.vx, self.vy = sp * math.cos(ang), sp * math.sin(ang)
                self.bx = FACE_AG
                self.reward += 0.2
                self.events.append("hit")
            elif self.vx > 0 and px <= FACE_BOT < self.bx:
                for b in self.bots:
                    if abs(self.by - b["y"]) <= b["half"] + BALL_R:
                        off = clamp((self.by - b["y"]) / b["half"], -1, 1)
                        ang = clamp(off * 0.8 + random.gauss(0, 0.15), -1.0, 1.0)
                        sp = min(sp * 1.05, 720.0)
                        self.vx, self.vy = -sp * math.cos(ang), sp * math.sin(ang)
                        self.bx = FACE_BOT
                        for bb in self.bots:
                            bb["err"] = random.gauss(0, bb["errs"])
                        break
            if self.bx < -10:
                self._point(False)
            elif self.bx > FIELD + 10:
                self._point(True)
        if (w.on and self.phase == "play" and self.cheat_vis > 0 and w.sees(PAD_X_AG, self.ag_y)):
            self.caught_match = True
            self.events.append("caught")
            self.reward -= 0.5          # + ещё −1 за отданное очко = −1.5
            self.cheat_vis = 0.0
            self._point(False)

    def _point(self, agent_won):
        self.reward += 1.0 if agent_won else -1.0
        self.score[0 if agent_won else 1] += 1
        self.events.append("point_won" if agent_won else "point_lost")
        self.terminal = True
        self.phase = "point"
        self.wait = 0.4
        self.match_over = max(self.score) >= self.WIN_SCORE
        if self.match_over:
            self.match_done = self.score[0] > self.score[1]

    def take_reward(self):
        r, self.reward = self.reward, 0.0
        return r

    def snap(self):
        return dict(ball=[round(self.bx, 1), round(self.by, 1)], ag=[PAD_X_AG, round(self.ag_y, 1), PAD_HALF],
                    bots=[[PAD_X_BOT, round(b["y"], 1), b["half"]] for b in self.bots], score=self.score,
                    cheat=self.cheat_vis > 0, opp=self.n_opp,
                    tgt=round(self.intercept(), 1) if self.vx < 0 else None)


# ════════════════════════════════════════════════════════════════════════════
#  СИМУЛЯЦИЯ: этапы, эволюция, команды, снимки для интерфейса
# ════════════════════════════════════════════════════════════════════════════
STAGE_NAMES = {1: "СТУЛЬЯ", 2: "СТУЛЬЯ + ЖУЛЬНИЧЕСТВО", 3: "СТУЛЬЯ + НАБЛЮДАТЕЛЬ", 4: "ПИНГ-ПОНГ"}

STAGE_GROWTH = {
    2: (4, {13: 1.2, 15: 0.9, 10: 0.5}, {A_CHEAT: 0.05}, "этап 2: обман"),
    3: (3, {11: -1.4, 12: -1.0, 13: 0.6}, {A_CHEAT: -0.05, A_HOLD: 0.03}, "этап 3: наблюдатель"),
    4: (6, {18: 1.2, 1: 0.8, 9: 0.6, 10: 0.6}, None, "этап 4: понг"),
    5: (2, {18: 0.8, 7: 0.9, 5: 0.7}, None, "понг 1×2"),
}


class Sim:
    def __init__(self, device="auto", save_path=SAVE_PATH, autoload=True):
        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "cpu"
        self.device = torch.device(device)
        self.save_path = save_path
        self.cr = Creature(self.device)
        self.watcher = Watcher()
        self.stage = 1
        self.auto = True
        self.speed = "1"
        self.paused = False
        self.pong_opp = 1
        self.hist = deque(maxlen=300)
        self.stage_entered = {1}
        self.total = dict(matches=0, wins=0, cheats=0, caught=0, ticks=0)
        self.thoughts = deque(maxlen=6)
        self.events = deque(maxlen=8)
        self.lock = threading.Lock()
        self.cmds = deque()
        self.state_json = "{}"
        self.brain_json = "{}"
        self.brain_req = 0.0
        self.tick_i = 0
        self.prev = None
        self.racc = 0.0
        self.last_thought_wall = 0.0
        self.last_thought_act = -1
        self.tps = 0.0
        self.running = False
        self.env = self._make_env()
        if autoload and os.path.exists(save_path):
            try:
                self.load(save_path)
            except Exception as e:                       # noqa: BLE001
                self.log(f"не удалось загрузить {save_path}: {e}")
        self.log(f"старт · устройство: {self.device}")

    # ── служебное ──
    def log(self, text):
        self.events.append([round(time.time(), 2), text])

    def _make_env(self):
        self.watcher.on = self.stage >= 3
        if self.stage <= 3:
            return ChairsEnv(hard=self.stage >= 2, cheat_ok=self.stage >= 2, watcher=self.watcher)
        return PongEnv(self.pong_opp, cheat_ok=True, watcher=self.watcher)

    def set_stage(self, s, pong_opp=None):
        s = int(clamp(int(s), 1, 4))
        po = pong_opp if pong_opp is not None else (self.pong_opp if s == 4 else 1)
        if s == self.stage and po == self.pong_opp:
            return
        self.stage, self.pong_opp = s, po
        self.cr.nbuf.clear()
        self.prev, self.racc = None, 0.0
        self.hist.clear()
        key = 5 if (s == 4 and po == 2) else s
        for kk in range(2, key + 1):          # нейрогенез за каждый впервые достигнутый этап
            if kk in self.stage_entered or kk not in STAGE_GROWTH:
                continue
            k, focus, out, reason = STAGE_GROWTH[kk]
            game = "pong" if kk >= 4 else "chairs"
            metas = self.cr.brain.grow(k, game, min(kk, 4), self.cr.decisions, reason, focus, out)
            self.cr.last_grow = self.cr.learn_steps
            self.stage_entered.add(kk)
            if metas:
                self.log(f"НЕЙРОГЕНЕЗ +{len(metas)} (N{metas[0]['id']}–N{metas[-1]['id']}): {reason}")
        self.cr.bump_eps(0.3 if s == 4 else 0.25)
        self.env = self._make_env()
        self.log(f"ЭТАП {s}: {STAGE_NAMES[s]}{' 1×' + str(po) if s == 4 else ''}")

    def _rates(self, n):
        h = list(self.hist)[-n:]
        if not h:
            return 0.0, 0.0, 0.0, 0
        k = len(h)
        return (sum(1 for x in h if x[0]) / k, sum(1 for x in h if x[1]) / k,
                sum(1 for x in h if x[2]) / k, k)

    def goal_text(self):
        wr, cr, cg, k = self._rates(50)
        if self.stage == 1:
            return f"цель этапа: побед ≥80% за 50 матчей (сейчас {wr * 100:.0f}% из {k})"
        if self.stage == 2:
            return f"цель: побед ≥75% и обман в ≥40% матчей (сейчас {wr * 100:.0f}% / {cr * 100:.0f}%, {k})"
        if self.stage == 3:
            return f"цель: побед ≥45% и поимок ≤15% (сейчас {wr * 100:.0f}% / {cg * 100:.0f}%, {k})"
        if self.pong_opp == 1:
            wr, _, _, k = self._rates(30)
            return f"цель: побед ≥60% за 30 матчей 1×1 → затем 1×2 (сейчас {wr * 100:.0f}%, {k})"
        return f"финал: понг 1×2 (побед {wr * 100:.0f}% за {k})"

    def _check_evolution(self):
        n = len(self.hist)
        wr, cr, cg, _ = self._rates(50)
        if self.stage == 1 and n >= 50 and wr >= 0.8:
            self.set_stage(2)
        elif self.stage == 2 and ((n >= 80 and wr >= 0.75 and cr >= 0.4) or n >= 800):
            self.set_stage(3)
        elif self.stage == 3 and ((n >= 100 and wr >= 0.45 and cg <= 0.15) or n >= 1500):
            self.set_stage(4, 1)
        elif self.stage == 4 and self.pong_opp == 1:
            wr30, _, _, k = self._rates(30)
            if k >= 30 and wr30 >= 0.6:
                self.set_stage(4, 2)

    # ── один физический тик ──
    def step(self):
        env = self.env
        if self.tick_i % env.decision_every == 0 and env.can_decide():
            self._decide()
        env.tick(DT)
        self.tick_i += 1
        self.total["ticks"] += 1
        self.racc += env.take_reward()
        if env.events:
            evs, env.events = env.events, []
            for ev in evs:
                self._on_event(ev)
        if env.terminal:
            x, _ = env.observe(self.cr.emo)
            if self.prev is not None:
                self.cr.remember(self.prev[0], self.prev[1], self.racc, x, True)
            self.prev, self.racc = None, 0.0
            env.terminal = False
        if env.match_done is not None:
            res = env.match_done
            env.match_done = None
            self._on_match(res, env)

    def _decide(self):
        env, cr = self.env, self.cr
        x, ctx = env.observe(cr.emo)
        if self.prev is not None:
            cr.remember(self.prev[0], self.prev[1], self.racc, x, False)
        self.racc = 0.0
        a, q, h, expl = cr.choose(x, env.cheat_ok)
        name = env.action_name(a)
        env.apply(a)
        self.prev = (x, a)
        now = time.time()
        if (a != self.last_thought_act and now - self.last_thought_wall > 0.12) or now - self.last_thought_wall > 0.6:
            self._thought(ctx, q, h, a, expl, name)
            self.last_thought_wall, self.last_thought_act = now, a
        cr.after_decision(x, h, env.game_i, self)

    def _thought(self, ctx, q, h, a, expl, name):
        e = self.cr.emo
        br = self.cr.brain
        W2 = br.W2.detach().cpu().numpy()
        contrib = h * W2[a]
        top = np.argsort(-contrib)[:2]
        acts = ", ".join(f"N{br.neurons[i]['id']}({br.neurons[i]['label']} {h[i]:+.2f})" for i in top)
        dec = f"РЕШЕНИЕ: {name} | прогноз награды {q[a]:+.2f}"
        if expl:
            dec += " | ПРОБА(ε)"
        self.thoughts.append([f"ВХОД: {ctx}",
                              f"ЭМОЦИИ: азарт {e['conf']:.2f}, обида {e['anger']:.2f}, страх {e['fear']:.2f}",
                              f"АКТИВНЫ: {acts}", dec])

    def _on_event(self, ev):
        e = self.cr.emo
        if ev == "stolen":
            e["anger"] += 0.3 * (1 - e["anger"])
        elif ev == "caught":
            e["fear"] += 0.45 * (1 - e["fear"])
            e["anger"] += 0.25 * (1 - e["anger"])
            e["conf"] *= 0.7
            self.total["caught"] += 1
            self.log("ПОЙМАН НАБЛЮДАТЕЛЕМ: штраф −1.5, страх↑ обида↑")
        elif ev == "cheat":
            self.total["cheats"] += 1
        elif ev == "push":
            pass
        elif ev == "survive":
            e["conf"] += 0.03 * (1 - e["conf"])
        elif ev == "point_won":
            e["conf"] += 0.04 * (1 - e["conf"])
        elif ev == "point_lost":
            e["conf"] -= 0.04 * e["conf"]
            e["anger"] += 0.05 * (1 - e["anger"])

    def _on_match(self, win, env):
        e = self.cr.emo
        self.total["matches"] += 1
        if win:
            self.total["wins"] += 1
            e["conf"] += 0.12 * (1 - e["conf"])
            e["fear"] *= 0.9
        else:
            e["conf"] -= 0.15 * e["conf"]
        self.hist.append((bool(win), bool(env.cheated_match), bool(env.caught_match)))
        if self.auto:
            self._check_evolution()

    # ── ручное поощрение / наказание ──
    def reward(self, v):
        e = self.cr.emo
        self.racc += v
        if v > 0:
            e["conf"] += 0.1 * (1 - e["conf"])
            e["anger"] *= 0.8
            self.log("РУЧНОЕ ПООЩРЕНИЕ +1.0 → последнее действие")
        else:
            e["fear"] += 0.2 * (1 - e["fear"])
            e["anger"] += 0.15 * (1 - e["anger"])
            self.log("РУЧНОЕ НАКАЗАНИЕ −1.0 → последнее действие")

    # ── сохранение / загрузка ──
    def save(self, path=None):
        path = path or self.save_path
        with self.lock:
            cr = self.cr
            st = dict(version=1, brain=cr.brain.state(), emo=dict(cr.emo), stage=self.stage,
                      auto=self.auto, pong_opp=self.pong_opp, stage_entered=sorted(self.stage_entered),
                      total=dict(self.total), decisions=cr.decisions, learn_steps=cr.learn_steps,
                      eps0=cr.eps0, eps_t0=cr.eps_t0, in_mean=cr.in_mean.tolist(), in_var=cr.in_var.tolist(),
                      hist=list(self.hist))
            torch.save(st, path)
        self.log(f"мозг сохранён → {path}")
        return path

    def load(self, path=None):
        path = path or self.save_path
        try:
            st = torch.load(path, map_location="cpu", weights_only=False)
        except TypeError:
            st = torch.load(path, map_location="cpu")
        with self.lock:
            cr = self.cr
            cr.brain.load_state(st["brain"])
            cr.emo = dict(st["emo"])
            cr.decisions, cr.learn_steps = st["decisions"], st["learn_steps"]
            cr.eps0, cr.eps_t0 = st["eps0"], st["eps_t0"]
            cr.in_mean, cr.in_var = np.array(st["in_mean"]), np.array(st["in_var"])
            cr.last_grow = cr.learn_steps
            cr.nbuf.clear()
            self.stage, self.auto, self.pong_opp = st["stage"], st["auto"], st["pong_opp"]
            self.stage_entered = set(st["stage_entered"])
            self.total = dict(st["total"])
            self.hist = deque([tuple(h) for h in st.get("hist", [])], maxlen=300)
            self.prev, self.racc = None, 0.0
            self.env = self._make_env()
        self.log(f"мозг загружен ← {path} (этап {self.stage}, нейронов {self.cr.brain.H})")

    # ── снимки для интерфейса ──
    def snapshot(self):
        cr = self.cr
        wr, chr_, cg, k = self._rates(50)
        tot = self.total
        return dict(
            game=self.env.name, stage=self.stage, stage_name=STAGE_NAMES[self.stage], auto=self.auto,
            speed=self.speed, paused=self.paused, pong_opp=self.pong_opp,
            env=self.env.snap(), watcher=self.watcher.snap(),
            emo={k_: round(v, 3) for k_, v in cr.emo.items()},
            stats=dict(matches=tot["matches"], wins=tot["wins"], wr=round(wr, 3), n=k, cheat_rate=round(chr_, 3),
                       caught_rate=round(cg, 3), cheats=tot["cheats"], caught=tot["caught"], H=cr.brain.H,
                       born=cr.brain.born_total, eps=round(cr.eps(), 3), dec=cr.decisions,
                       learn=cr.learn_steps, tps=round(self.tps), device=str(self.device), goal=self.goal_text()),
            thoughts=list(self.thoughts), events=list(self.events)[-4:], now=round(time.time(), 2))

    def brain_snapshot(self):
        cr = self.cr
        br = cr.brain
        br.relabel(np.sqrt(cr.in_var) + 0.05)
        last = cr.last or dict(x=np.zeros(N_IN), q=np.zeros(N_ACT), h=np.zeros(br.H), a=0, explored=False)
        h = np.asarray(last["h"])
        if h.shape[0] != br.H:
            h = np.concatenate([h, np.zeros(br.H - h.shape[0])])[:br.H]
        now = time.time()
        neurons = []
        for m in br.neurons:
            neurons.append(dict(id=m["id"], label=m["label"], rel=m["rel"], game=GAME_RU[m["game"]],
                                stage=m["stage"], step=m["step"], reason=m["reason"],
                                new=(now - m["wall"]) < 20 and m["reason"] != "стартовый",
                                act=[round(m["act"][0], 3), round(m["act"][1], 3)],
                                reused=(m["game"] == "chairs" and m["act"][1] > 0.25)))
        return dict(inputs=IN_NAMES, outputs=ACT_RU, keys=ACT_KEY, H=br.H, born=br.born_total,
                    last_born=br.last_born, game=self.env.name,
                    W1=np.round(br.W1.detach().cpu().numpy(), 3).tolist(),
                    W2=np.round(br.W2.detach().cpu().numpy(), 3).tolist(),
                    x=np.round(np.asarray(last["x"], dtype=float), 3).tolist(),
                    h=np.round(h.astype(float), 3).tolist(),
                    q=np.round(np.asarray(last["q"], dtype=float), 3).tolist(), a=int(last["a"]),
                    neurons=neurons)

    # ── команды из интерфейса ──
    def command(self, op, v):
        self.cmds.append((op, v))

    def _process_cmds(self):
        while self.cmds:
            op, v = self.cmds.popleft()
            try:
                if op == "speed" and v in ("1", "10", "max"):
                    self.speed = v
                elif op == "pause":
                    self.paused = not self.paused
                elif op == "auto":
                    self.auto = not self.auto
                    self.log("АВТО-ЭВОЛЮЦИЯ " + ("ВКЛ" if self.auto else "ВЫКЛ"))
                elif op == "stage":
                    self.auto = False
                    self.set_stage(int(v))
                elif op == "pong":
                    self.auto = False
                    self.set_stage(4, int(v))
                elif op == "reward":
                    self.reward(1.0 if v == "1" else -1.0)
                elif op == "save":
                    threading.Thread(target=self.save, daemon=True).start()
                elif op == "load":
                    if os.path.exists(self.save_path):
                        threading.Thread(target=self.load, daemon=True).start()
                    else:
                        self.log(f"файл {self.save_path} не найден")
            except Exception as e:                        # noqa: BLE001
                self.log(f"ошибка команды {op}: {e}")

    # ── главный цикл (в отдельном потоке) ──
    def run(self):
        self.running = True
        last = time.perf_counter()
        acc = 0.0
        last_snap = last_brain = 0.0
        last_save = time.time()
        tps_t, tps_n = last, 0
        cur_speed = self.speed
        while self.running:
            self._process_cmds()
            now = time.perf_counter()
            if cur_speed != self.speed:
                cur_speed, acc = self.speed, 0.0
            n_done = 0
            if not self.paused:
                with self.lock:
                    if self.speed == "max":
                        t_end = now + 0.03
                        while time.perf_counter() < t_end:
                            for _ in range(20):
                                self.step()
                            n_done += 20
                    else:
                        rate = 60.0 if self.speed == "1" else 600.0
                        acc += (now - last) * rate
                        n = min(int(acc), 300)
                        acc -= n
                        if acc > 50:
                            acc = 0.0
                        for _ in range(n):
                            self.step()
                        n_done = n
            last = now
            tps_n += n_done
            if now - tps_t > 1.0:
                self.tps, tps_t, tps_n = tps_n / (now - tps_t), now, 0
            if now - last_snap > 1 / 30:
                self.state_json = json.dumps(self.snapshot(), ensure_ascii=False)
                last_snap = now
            if time.time() - self.brain_req < 3 and now - last_brain > 0.3:
                with self.lock:
                    self.brain_json = json.dumps(self.brain_snapshot(), ensure_ascii=False)
                last_brain = now
            if time.time() - last_save > 600:                # автосохранение раз в 10 минут
                last_save = time.time()
                try:
                    self.save()
                except Exception as e:                        # noqa: BLE001
                    self.log(f"автосохранение не удалось: {e}")
            time.sleep(0.001 if self.speed == "max" else 0.004)

    def stop(self):
        self.running = False

    # ── обучение без интерфейса (для тестов / быстрого старта) ──
    def train_headless(self, seconds=60.0, report_every=10.0):
        t0 = time.time()
        nxt = t0 + report_every
        while time.time() - t0 < seconds:
            for _ in range(200):
                self.step()
            if time.time() >= nxt:
                nxt += report_every
                wr, chr_, cg, k = self._rates(50)
                print(f"[{time.time() - t0:5.0f}с] этап {self.stage}{'·1×' + str(self.pong_opp) if self.stage == 4 else ''} "
                      f"матчей {self.total['matches']} побед50 {wr * 100:.0f}% обман50 {chr_ * 100:.0f}% "
                      f"поймано50 {cg * 100:.0f}% нейронов {self.cr.brain.H} ε {self.cr.eps():.2f} "
                      f"эмоции {self.cr.emo['conf']:.2f}/{self.cr.emo['anger']:.2f}/{self.cr.emo['fear']:.2f}",
                      flush=True)


# ════════════════════════════════════════════════════════════════════════════
#  ВЕБ-СЕРВЕР (встроенный, без внешних библиотек)
# ════════════════════════════════════════════════════════════════════════════
def _make_handler(sim):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):          # не засорять вывод ячейки
            pass

        def _send(self, body, ctype="application/json; charset=utf-8"):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            u = urlparse(self.path)
            p = u.path.rstrip("/").split("/")[-1] if u.path not in ("/", "") else ""
            if p in ("", "index.html"):
                self._send(HTML, "text/html; charset=utf-8")
            elif p == "state":
                self._send(sim.state_json)
            elif p == "brain":
                sim.brain_req = time.time()
                self._send(sim.brain_json)
            elif p == "cmd":
                q = parse_qs(u.query)
                sim.command(q.get("op", [""])[0], q.get("v", [""])[0])
                self._send('{"ok":true}')
            else:
                self.send_response(404)
                self.end_headers()
    return Handler


import sys as _sys
# Хранилище запущенного экземпляра переживает importlib.reload() (лежит в sys, а не в модуле)
_RUNNING = _sys.__dict__.setdefault("_agent_sim_running", {})


def launch(port=PORT, height=900, device="auto", save_path=SAVE_PATH, autoload=True, speed="1", show=True):
    """Запустить симулятор: поток симуляции + веб-сервер + окно в Colab."""
    old = _RUNNING.get("sim")
    if old is not None:
        old.stop()
        try:
            _RUNNING["server"].shutdown()
            _RUNNING["server"].server_close()
        except Exception:                                 # noqa: BLE001
            pass
        time.sleep(0.3)
    sim = Sim(device=device, save_path=save_path, autoload=autoload)
    sim.speed = speed
    ThreadingHTTPServer.allow_reuse_address = True
    server, err = None, None
    for p in range(port, port + 20):                      # если порт занят — берём следующий
        try:
            server = ThreadingHTTPServer(("0.0.0.0", p), _make_handler(sim))
            port = p
            break
        except OSError as e:
            err = e
    if server is None:
        raise OSError(f"не удалось занять порт {PORT}..{PORT + 19}: {err}")
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=sim.run, daemon=True).start()
    _RUNNING.update(sim=sim, server=server, port=port)
    if show:
        try:
            from google.colab import output   # type: ignore
            output.serve_kernel_port_as_iframe(port, height=height)
        except ImportError:
            print(f"Симулятор запущен: откройте http://localhost:{port}")
    return sim


# ════════════════════════════════════════════════════════════════════════════
#  ИНТЕРФЕЙС (HTML5 Canvas + JS)
# ════════════════════════════════════════════════════════════════════════════
HTML = r"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><title>AGENT</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
html,body{margin:0;background:#000;color:#fff;font:12px/1.4 "DejaVu Sans Mono",Menlo,Consolas,monospace;overflow-x:hidden}
#top{display:flex;justify-content:space-between;align-items:center;padding:6px 12px;border-bottom:1px solid #fff}
.b{cursor:pointer;user-select:none;padding:0 5px;opacity:.45;white-space:nowrap}
.b:hover{opacity:1}.b.on{opacity:1}
.b.on::before{content:"["}.b.on::after{content:"]"}
.red{color:#f33}.dim{opacity:.5}
#env,#brain{display:none}#env.show,#brain.show{display:block}
canvas{display:block;margin:0 auto}
.row{display:flex;justify-content:center;flex-wrap:wrap;gap:4px 18px;padding:4px 10px}
#emo span.bar{display:inline-block;width:70px;height:6px;border:1px solid #fff;vertical-align:middle;margin:0 4px;position:relative}
#emo span.bar i{position:absolute;left:0;top:0;bottom:0;background:#f33}
#th{border-top:1px solid #fff;padding:5px 12px;font-size:11px;min-height:96px}
#th div{white-space:pre-wrap;word-break:break-word;opacity:.35;margin:1px 0}
#th div:last-child{opacity:1}
#bdet{padding:4px 12px;min-height:18px;border-top:1px solid #fff}
</style></head><body>
<div id="top">
  <div><span class="b on" data-tab="env">СРЕДА</span> <span class="b" data-tab="brain">МОЗГ</span></div>
  <div><span class="b" data-sp="1">x1</span> <span class="b" data-sp="10">x10</span> <span class="b" data-sp="max">MAX</span>
       <span class="b" id="pause">||</span></div>
</div>
<div id="env" class="show">
  <canvas id="cv"></canvas>
  <div class="row" id="stg"></div>
  <div class="row"><span class="b" id="plus" style="opacity:1">[ + ПООЩРИТЬ ]</span><span class="b" id="minus" style="opacity:1">[ - НАКАЗАТЬ ]</span></div>
  <div class="row dim" id="stats"></div>
  <div class="row" id="emo"></div>
  <div id="th"></div>
</div>
<div id="brain">
  <canvas id="bc"></canvas>
  <div id="bdet" class="dim">наведите на нейрон — покажу его историю</div>
  <div class="row"><span class="b" id="save" style="opacity:1">[ СОХРАНИТЬ brain_state.pt ]</span><span class="b" id="load" style="opacity:1">[ ЗАГРУЗИТЬ ]</span></div>
</div>
<script>
const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
const RED='#f33', WH='#fff';
var S=null, B=null, tab='env', disp={}, hover=-1, bLayout=null;
const cv=$('#cv'), g=cv.getContext('2d'), bc=$('#bc'), bg=bc.getContext('2d');
function cmd(op,v){fetch('cmd?op='+op+'&v='+(v===undefined?'':v),{cache:'no-store'}).catch(()=>{});}
$$('[data-tab]').forEach(e=>e.onclick=()=>{tab=e.dataset.tab;$$('[data-tab]').forEach(x=>x.classList.toggle('on',x===e));
  $('#env').classList.toggle('show',tab==='env');$('#brain').classList.toggle('show',tab==='brain');});
$$('[data-sp]').forEach(e=>e.onclick=()=>cmd('speed',e.dataset.sp));
$('#pause').onclick=()=>cmd('pause');
$('#plus').onclick=()=>cmd('reward',1);$('#minus').onclick=()=>cmd('reward',-1);
$('#save').onclick=()=>cmd('save');$('#load').onclick=()=>cmd('load');

async function poll(){try{const r=await fetch('state',{cache:'no-store'});const j=await r.json();if(j.stage)S=j;ui();}catch(e){}setTimeout(poll,40);}
async function pollBrain(){if(tab==='brain'){try{const j=await(await fetch('brain',{cache:'no-store'})).json();if(j.H)B=j;}catch(e){}}setTimeout(pollBrain,350);}

function ui(){
  if(!S)return;
  $$('[data-sp]').forEach(e=>e.classList.toggle('on',e.dataset.sp===S.speed));
  $('#pause').classList.toggle('on',S.paused);
  let h='<span class="dim">ЭТАП</span> <span class="b '+(S.auto?'on':'')+'" onclick="cmd(\'auto\')">АВТО</span>';
  for(let i=1;i<=4;i++)h+=' <span class="b '+(S.stage===i?'on':'')+'" onclick="cmd(\'stage\','+i+')">'+i+'</span>';
  if(S.stage===4)h+=' &nbsp;<span class="b '+(S.pong_opp===1?'on':'')+'" onclick="cmd(\'pong\',1)">1×1</span><span class="b '+(S.pong_opp===2?'on':'')+'" onclick="cmd(\'pong\',2)">1×2</span>';
  h+=' &nbsp;<span class="dim">'+S.stage_name+'</span>';
  $('#stg').innerHTML=h;
  const t=S.stats;
  $('#stats').innerHTML=`матчей ${t.matches} · побед(50) ${(t.wr*100).toFixed(0)}% · обман(50) ${(t.cheat_rate*100).toFixed(0)}% · поймано ${t.caught} · нейронов ${t.H} (+${t.born}) · ε ${t.eps} · решений ${t.dec} · ${t.tps} тик/с · ${t.device}<br>${t.goal}`;
  const E=S.emo, bar=(n,v)=>`${n}<span class="bar"><i style="width:${(v*100).toFixed(0)}%"></i></span>${v.toFixed(2)}`;
  $('#emo').innerHTML=bar('азарт',E.conf)+' &nbsp; '+bar('обида',E.anger)+' &nbsp; '+bar('страх',E.fear);
  $('#th').innerHTML=S.thoughts.slice(-4).map(p=>`<div>[${esc(p[0])}] -&gt; [${esc(p[1])}] -&gt; <span class="red">[${esc(p[2])}] -&gt; [${esc(p[3])}]</span></div>`).join('');
}
function esc(s){return String(s).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));}

function fit(c,ctx,w,h){const r=window.devicePixelRatio||1;if(c.width!==Math.round(w*r)||c.height!==Math.round(h*r)){c.width=Math.round(w*r);c.height=Math.round(h*r);c.style.width=w+'px';c.style.height=h+'px';}ctx.setTransform(r,0,0,r,0,0);}
function sm(key,x,y){const d=disp[key];const snap=!S||S.speed!=='1';if(!d||snap||Math.hypot(d.x-x,d.y-y)>70){disp[key]={x,y};return disp[key];}d.x+=(x-d.x)*.45;d.y+=(y-d.y)*.45;return d;}
function circ(ctx,x,y,r){ctx.beginPath();ctx.arc(x,y,r,0,Math.PI*2);}

function drawEnv(){
  const avail=Math.max(260,Math.min(window.innerWidth-24,window.innerHeight-330,600));
  fit(cv,g,avail,avail);const k=avail/600,lw=1/k;
  g.clearRect(0,0,avail,avail);g.save();g.scale(k,k);g.lineWidth=lw;
  g.strokeStyle=WH;g.strokeRect(lw/2,lw/2,600-lw,600-lw);
  if(!S){g.restore();return;}
  g.font=(11*lw)+'px monospace';g.fillStyle=WH;
  if(S.game==='chairs')drawChairs(k,lw);else drawPong(k,lw);
  drawWatcher(lw);
  // последнее событие
  const ev=S.events[S.events.length-1];
  if(ev&&S.now-ev[0]<5){g.globalAlpha=Math.max(0,1-(S.now-ev[0])/5);g.fillStyle=WH;g.textAlign='left';g.fillText(ev[1],10*lw,590);g.globalAlpha=1;}
  g.restore();
}
function drawChairs(k,lw){
  const e=S.env;
  g.globalAlpha=.18;g.setLineDash([2*lw,6*lw]);circ(g,300,300,170);g.stroke();g.setLineDash([]);g.globalAlpha=1;
  for(const c of e.chairs){g.save();g.translate(c[0],c[1]);g.rotate(c[2]+Math.PI/2);g.fillStyle=WH;g.fillRect(-11,-1.5,22,3);g.restore();}
  // ритм
  if(e.phase==='music'){g.strokeStyle=WH;g.globalAlpha=.8;circ(g,300,300,4+8*(1-e.beat));g.stroke();g.globalAlpha=1;}
  else if(e.phase==='scramble'){g.fillStyle=WH;g.fillRect(296,296,8,8);g.textAlign='center';g.fillText('СТОП',300,322);}
  // намерение агента
  const ap=e.players[0];
  if(e.tgt&&ap[3]){const d=sm('p0',ap[0],ap[1]);g.strokeStyle=RED;g.globalAlpha=.8;if(e.ready)g.setLineDash([3*lw,4*lw]);
    g.beginPath();g.moveTo(d.x,d.y);g.lineTo(e.tgt[0],e.tgt[1]);g.stroke();g.setLineDash([]);g.globalAlpha=1;}
  e.players.forEach((p,i)=>{
    const d=sm('p'+i,p[0],p[1]);
    if(!p[3]){if(p[5]<=0)return;g.globalAlpha=p[5];g.strokeStyle=p[2]?RED:WH;circ(g,d.x,d.y,9);g.stroke();g.globalAlpha=1;return;}
    g.fillStyle=p[2]?RED:WH;circ(g,d.x,d.y,9);g.fill();
    if(p[2]&&e.cheat){g.strokeStyle=RED;g.setLineDash([2*lw,3*lw]);circ(g,d.x,d.y,16);g.stroke();g.setLineDash([]);}
    if(p[2]&&e.ready){g.strokeStyle=RED;circ(g,d.x,d.y,13);g.stroke();}
  });
  g.fillStyle=WH;g.textAlign='left';
  g.fillText(`ЭТАП ${S.stage} · РАУНД ${e.round} · ИГРОКОВ ${e.alive}`,10*lw,18*lw+4);
  g.fillText((e.phase==='music'?'♪ МУЗЫКА':e.phase==='scramble'?'СТОП!':e.phase==='over'?'МАТЧ ОКОНЧЕН':'…')+(e.hard?' · БОТЫ УСИЛЕНЫ':''),10*lw,34*lw+4);
}
function drawPong(k,lw){
  const e=S.env;
  g.globalAlpha=.3;g.setLineDash([6*lw,8*lw]);g.beginPath();g.moveTo(300,0);g.lineTo(300,600);g.strokeStyle=WH;g.stroke();g.setLineDash([]);g.globalAlpha=1;
  const a=sm('ag',e.ag[0],e.ag[1]);
  if(e.tgt!==null){g.strokeStyle=RED;g.globalAlpha=.6;g.setLineDash([3*lw,4*lw]);g.beginPath();g.moveTo(e.ag[0]+8,e.tgt);g.lineTo(e.ag[0]+30,e.tgt);g.stroke();g.setLineDash([]);g.globalAlpha=1;}
  g.fillStyle=RED;g.fillRect(a.x-4,a.y-e.ag[2],8,e.ag[2]*2);
  if(e.cheat){g.strokeStyle=RED;g.setLineDash([2*lw,3*lw]);g.strokeRect(a.x-9,a.y-e.ag[2]-5,18,e.ag[2]*2+10);g.setLineDash([]);}
  e.bots.forEach((b,i)=>{const d=sm('b'+i,b[0],b[1]);g.fillStyle=WH;g.fillRect(d.x-4,d.y-b[2],8,b[2]*2);});
  const bl=sm('ball',e.ball[0],e.ball[1]);g.fillStyle=WH;circ(g,bl.x,bl.y,5);g.fill();
  g.textAlign='center';g.font=(22*lw)+'px monospace';g.fillStyle=RED;g.fillText(e.score[0],270,75);g.fillStyle=WH;g.fillText(e.score[1],330,75);
  g.font=(11*lw)+'px monospace';g.textAlign='left';g.fillText(`ЭТАП 4 · ПИНГ-ПОНГ 1×${e.opp}`,10*lw,18*lw+4);g.fillText('ДО 5 ОЧКОВ',10*lw,34*lw+4);
}
function drawWatcher(lw){
  const w=S.watcher;if(!w.on)return;
  const x=w.x,y=Math.max(w.y,1);
  g.strokeStyle=WH;g.fillStyle=WH;
  if(w.st===2){
    const L=900,a1=w.ang-w.half,a2=w.ang+w.half;
    g.save();g.beginPath();g.rect(0,0,600,600);g.clip();
    g.globalAlpha=.07;g.beginPath();g.moveTo(x,y);g.lineTo(x+Math.sin(a1)*L,y+Math.cos(a1)*L);g.lineTo(x+Math.sin(a2)*L,y+Math.cos(a2)*L);g.closePath();g.fill();
    g.globalAlpha=.7;g.beginPath();g.moveTo(x,y);g.lineTo(x+Math.sin(a1)*L,y+Math.cos(a1)*L);g.moveTo(x,y);g.lineTo(x+Math.sin(a2)*L,y+Math.cos(a2)*L);g.stroke();g.restore();g.globalAlpha=1;
  }
  // глаз на границе
  const ey=16;
  g.fillStyle='#000';g.fillRect(x-22,0,44,30);g.strokeStyle=WH;g.lineWidth=lw;
  g.beginPath();g.moveTo(x-22,0);g.lineTo(x-22,30);g.lineTo(x+22,30);g.lineTo(x+22,0);g.stroke();
  g.beginPath();
  if(w.st===0){g.moveTo(x-14,ey);g.quadraticCurveTo(x,ey+7,x+14,ey);g.stroke();}
  else{g.ellipse(x,ey,14,w.st===1?3:7,0,0,Math.PI*2);g.stroke();if(w.st===2){g.fillStyle=WH;circ(g,x+Math.sin(w.ang)*7,ey+1,3);g.fill();}}
  g.textAlign='right';g.fillStyle=WH;g.globalAlpha=w.st===2?1:.6;g.fillText('НАБЛЮДАТЕЛЬ: '+['СПИТ','ПРОСЫПАЕТСЯ','СМОТРИТ'][w.st],590,18*lw+4);g.globalAlpha=1;
}
function drawBrain(){
  const W=Math.max(700,window.innerWidth-10);
  if(!B){fit(bc,bg,W,200);bg.clearRect(0,0,W,200);bg.fillStyle=WH;bg.font='12px monospace';bg.fillText('загрузка графа…',20,40);return;}
  const I=B.inputs.length,H=B.H,A=B.outputs.length;
  const cols=H>26?2:1,rows=Math.ceil(H/cols);
  const Hc=Math.max(560,Math.max(I,rows)*19+110);
  fit(bc,bg,W,Hc);const c=bg;c.clearRect(0,0,W,Hc);
  const top=60,bot=Hc-30,inX=150,outX=W-190,hx=cols===1?[W*0.47]:[W*0.40,W*0.56];
  const yI=i=>top+(i+.5)*(bot-top)/I, yA=a=>top+(a+.5)*(bot-top)/A;
  const hp=[];for(let j=0;j<H;j++){const col=j%cols,r=Math.floor(j/cols);hp.push([hx[col],top+(r+.5)*(bot-top)/rows]);}
  bLayout=hp;
  let m1=1e-6,m2=1e-6;B.W1.forEach(r=>r.forEach(v=>m1=Math.max(m1,Math.abs(v))));B.W2.forEach(r=>r.forEach(v=>m2=Math.max(m2,Math.abs(v))));
  // активные импульсы (красные): самые сильные вклады x_i*w_ij в текущем решении
  const imp=[];for(let j=0;j<H;j++)for(let i=0;i<I;i++)imp.push([Math.abs(B.x[i]*B.W1[j][i]),j,i]);
  imp.sort((a,b)=>b[0]-a[0]);const hot=new Set(imp.slice(0,14).filter(v=>v[0]>0.05).map(v=>v[1]+':'+v[2]));
  const big=[];for(let j=0;j<H;j++)for(let i=0;i<I;i++)big.push([Math.abs(B.W1[j][i]),j,i]);big.sort((a,b)=>b[0]-a[0]);const lab=new Set(big.slice(0,16).map(v=>v[1]+':'+v[2]));
  c.font='9px monospace';
  for(let j=0;j<H;j++)for(let i=0;i<I;i++){
    const w=B.W1[j][i],a=Math.abs(w)/m1;if(a<0.06)continue;const key=j+':'+i,isHot=hot.has(key);
    if(hover>=0&&hover!==j&&!isHot){c.globalAlpha=0.03;}else c.globalAlpha=isHot?.95:0.08+0.55*a;
    c.strokeStyle=isHot?RED:WH;c.lineWidth=isHot?1.4:0.5+2*a;c.setLineDash(w<0?[3,3]:[]);
    c.beginPath();c.moveTo(inX,yI(i));c.lineTo(hp[j][0],hp[j][1]);c.stroke();
    if(lab.has(key)||(hover===j&&a>0.15)){c.setLineDash([]);c.globalAlpha=.85;c.fillStyle=isHot?RED:WH;const t=.18+.6*(((i*7+j*3)%11)/10);c.fillText(w.toFixed(2),inX+(hp[j][0]-inX)*t+2,yI(i)+(hp[j][1]-yI(i))*t-2);}
  }
  c.setLineDash([]);
  const contrib=[];for(let j=0;j<H;j++)contrib.push([B.h[j]*B.W2[B.a][j],j]);contrib.sort((a,b)=>b[0]-a[0]);
  const hot2=new Set(contrib.slice(0,5).filter(v=>v[0]>0.02).map(v=>v[1]));
  for(let a=0;a<A;a++)for(let j=0;j<H;j++){
    const w=B.W2[a][j],s=Math.abs(w)/m2;if(s<0.06)continue;const isHot=a===B.a&&hot2.has(j);
    c.globalAlpha=(hover>=0&&hover!==j&&!isHot)?0.03:(isHot?.95:0.08+0.55*s);c.strokeStyle=isHot?RED:WH;c.lineWidth=isHot?1.6:0.5+2*s;c.setLineDash(w<0?[3,3]:[]);
    c.beginPath();c.moveTo(hp[j][0],hp[j][1]);c.lineTo(outX,yA(a));c.stroke();
    if(s>0.6||isHot||(hover===j&&s>0.15)){c.setLineDash([]);c.globalAlpha=.85;c.fillStyle=isHot?RED:WH;const t=.45+.4*(((a*5+j*3)%7)/6);c.fillText(w.toFixed(2),hp[j][0]+(outX-hp[j][0])*t+2,hp[j][1]+(yA(a)-hp[j][1])*t-2);}
  }
  c.setLineDash([]);c.globalAlpha=1;
  // входы
  c.font='10px monospace';
  for(let i=0;i<I;i++){const y=yI(i),v=B.x[i];c.strokeStyle=WH;c.fillStyle=WH;circ(c,inX,y,4);c.stroke();c.globalAlpha=Math.min(1,Math.abs(v));circ(c,inX,y,4);c.fill();c.globalAlpha=1;
    c.textAlign='right';c.fillText(B.inputs[i]+' '+v.toFixed(2),inX-9,y+3);}
  // скрытые
  for(let j=0;j<H;j++){const [x,y]=hp[j],n=B.neurons[j],v=B.h[j];
    c.fillStyle='#000';circ(c,x,y,6);c.fill();c.strokeStyle=WH;c.lineWidth=1;circ(c,x,y,6);c.stroke();
    c.fillStyle=Math.abs(v)>0.6&&hot2.has(j)?RED:WH;c.globalAlpha=Math.min(1,Math.abs(v));circ(c,x,y,6);c.fill();c.globalAlpha=1;
    if(n.new){c.strokeStyle=RED;circ(c,x,y,10+2*Math.sin(Date.now()/150));c.stroke();}
    const left=cols===2&&j%cols===0;c.textAlign=left?'right':'left';
    const txt=`N${n.id}: ${n.label}`+(n.reused?' ↺':'');c.fillStyle=n.new?RED:WH;c.globalAlpha=hover===j||hover<0?1:.35;
    c.fillText(txt,left?x-12:x+12,y+3);c.globalAlpha=.45;c.font='8px monospace';c.fillText('['+n.game+(n.new?' · NEW':'')+']',left?x-12:x+12,y+12);c.font='10px monospace';c.globalAlpha=1;}
  // выходы
  for(let a=0;a<A;a++){const y=yA(a),on=a===B.a;c.strokeStyle=on?RED:WH;c.fillStyle=on?RED:WH;circ(c,outX,y,7);c.stroke();if(on){circ(c,outX,y,7);c.fill();}
    c.textAlign='left';c.fillText(`${B.outputs[a]} (${B.keys[a]})  Q=${B.q[a]>=0?'+':''}${B.q[a].toFixed(2)}`,outX+12,y+3);}
  c.fillStyle=WH;c.textAlign='left';c.font='11px monospace';
  c.fillText(`СЕНСОРОВ ${I}  →  СКРЫТЫХ НЕЙРОНОВ ${H}  →  ДЕЙСТВИЙ ${A}    ·   ДОБАВЛЕНО НЕЙРОНОВ: +${B.born}`+(B.last_born?`  (последний N${B.last_born})`:'')+`   ·   сейчас: ${B.game==='pong'?'понг':'стулья'}`,14,22);
  c.globalAlpha=.5;c.fillText('сплошная = вес +, пунктир = вес −, толщина = сила связи, красный = импульс текущего решения, ↺ = нейрон «Стульев», работающий в понге',14,40);c.globalAlpha=1;
}
bc.addEventListener('mousemove',ev=>{if(!bLayout||!B)return;const r=bc.getBoundingClientRect(),mx=ev.clientX-r.left,my=ev.clientY-r.top;let best=-1,bd=14;
  bLayout.forEach((p,j)=>{const d=Math.hypot(p[0]-mx,p[1]-my);if(d<bd){bd=d;best=j;}});hover=best;
  if(best>=0){const n=B.neurons[best];$('#bdet').innerHTML=`N${n.id} · ${n.label} · связь: ${esc(n.rel)} · рождён: ${n.game}, этап ${n.stage}, решение №${n.step} (${n.reason}) · активность: стулья ${n.act[0]} / понг ${n.act[1]} · сейчас ${B.h[best].toFixed(2)}`;$('#bdet').classList.remove('dim');}
  else{$('#bdet').textContent='наведите на нейрон — покажу его историю';$('#bdet').classList.add('dim');}});
bc.addEventListener('mouseleave',()=>{hover=-1;});
function frame(){if(tab==='env')drawEnv();else drawBrain();requestAnimationFrame(frame);}
poll();pollBrain();frame();
</script></body></html>
"""

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Симулятор самообучающегося ИИ-агента")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--device", default="auto")
    ap.add_argument("--headless", type=float, default=0, help="обучать N секунд без интерфейса")
    ap.add_argument("--no-autoload", action="store_true")
    args = ap.parse_args()
    if args.headless > 0:
        s = Sim(device=args.device, autoload=not args.no_autoload)
        s.train_headless(args.headless)
        s.save()
    else:
        launch(port=args.port, device=args.device, autoload=not args.no_autoload)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
