# -*- coding: utf-8 -*-
"""Собирает agent_sim_colab.ipynb из agent_sim.py (чтобы ноутбук и код не расходились).
Запуск:  python make_notebook.py
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
code = open(os.path.join(HERE, "agent_sim.py"), encoding="utf-8").read()


def md(text):
    return {"cell_type": "markdown", "metadata": {}, "source": text.strip("\n").splitlines(True)}


def py(text, title=None):
    meta = {"cellView": "form"} if title else {}
    return {"cell_type": "code", "metadata": meta, "execution_count": None, "outputs": [],
            "source": text.strip("\n").splitlines(True)}


cells = [
    md("""
# 🔴 Симулятор самообучающегося ИИ-агента

**Что это:** маленькое «живое существо» (красный кружок) с нейросетью-мозгом. Оно само учится играть:

1. **«Стулья»** — успеть сесть на свободный стул, когда остановится музыка.
2. **Жульничество** — когда агент побеждает в 80% матчей, боты становятся сильнее, а агенту открывается скрытое действие «обман» (ранний старт, толчок бота со стула).
3. **Наблюдатель** — «глаз» сверху поля. Поймал на обмане → большой штраф, растут *страх* и *обида*.
4. **Пинг-Понг** — тот же мозг (с памятью!) переносится в новую игру, достраивая новые нейроны.

**Как запустить (2 шага):**
1. `Среда выполнения → Сменить среду выполнения → GPU` (не обязательно — работает и на CPU).
2. Нажмите ▶ на ячейке **1**, затем на ячейке **2**. Внизу ячейки 2 появится окно симулятора.

Наверху окна: вкладки `[СРЕДА]` / `[МОЗГ]` и скорость `x1 / x10 / MAX` (MAX — максимально быстро учиться).
"""),
    md("### 1. Код симулятора (просто запустите эту ячейку — она создаст файл `agent_sim.py`)"),
    py("%%writefile agent_sim.py\n" + code),
    md("### 2. Запуск"),
    py("""
#@title 2. Запуск симулятора { display-mode: "form" }
#@markdown Хотите, чтобы мозг сохранялся между сессиями Colab? Включите сохранение на Google Диск:
SAVE_TO_DRIVE = False  #@param {type:"boolean"}

import importlib, agent_sim
importlib.reload(agent_sim)

save_path = "brain_state.pt"
if SAVE_TO_DRIVE:
    from google.colab import drive
    drive.mount("/content/drive")
    save_path = "/content/drive/MyDrive/brain_state.pt"

# Если файл мозга уже есть — он загрузится автоматически, и обучение продолжится.
sim = agent_sim.launch(height=920, save_path=save_path)
""", title=True),
    md("""
### 3. Управление из кода (по желанию)

Всё это есть и в окне, но можно и командами:
"""),
    py("""
sim.save()                      # сохранить мозг в brain_state.pt
# sim.load()                    # загрузить мозг из файла
# sim.command("speed", "max")   # скорость: "1", "10", "max"
# sim.command("stage", "4")     # перейти на этап 1..4 вручную (авто-эволюция выключится)
# sim.command("auto", "")       # включить/выключить авто-эволюцию
# sim.command("reward", "1")    # поощрить (+1) ;  "-1" — наказать
print(sim.goal_text())
print("нейронов:", sim.cr.brain.H, "| матчей:", sim.total["matches"])
"""),
    md("""
### 4. Скачать файл мозга на компьютер (по желанию)
"""),
    py("""
from google.colab import files
files.download(sim.save())
"""),
]

nb = {"cells": cells,
      "metadata": {"accelerator": "GPU", "colab": {"provenance": [], "name": "agent_sim_colab.ipynb"},
                   "kernelspec": {"display_name": "Python 3", "name": "python3"},
                   "language_info": {"name": "python"}},
      "nbformat": 4, "nbformat_minor": 0}

out = os.path.join(HERE, "agent_sim_colab.ipynb")
with open(out, "w", encoding="utf-8") as f:
    json.dump(nb, f, ensure_ascii=False, indent=1)
print("готово:", out)
