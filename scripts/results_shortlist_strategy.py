"""Strategy descriptions built from the parameters of a published configuration."""

from __future__ import annotations

from decimal import Decimal
from typing import Any


def _number(value: object) -> str:
    return str(value).replace(".", ",")


def strategy_rules(
    parameters: dict[str, Any],
    *,
    limit_orders: bool = False,
    strict_crossing: bool = False,
    immediate_seed: bool = False,
) -> list[tuple[str, str]]:
    rules = [
        (
            "Условия прогона",
            "Пустой старт, отдельная сетка для каждой пары, покупки без ограничения депозитом. "
            "BUY — минимальный лот по правилам пары. Исполнение полное. "
            "Комиссия — 0,2% от суммы сделки. OHLC и OLHC различаются порядком цен в минуте.",
        )
    ]
    if strict_crossing:
        rules.append(
            (
                "Исполнение LIMIT",
                "Округление по шагу биржи — BUY вниз, SELL вверх. В сравнении float32 "
                "BUY срабатывает при архивной цене строго ниже лимита, SELL — строго выше. "
                "При равенстве заявка ждёт. Цена сделки — точный лимит.",
            )
        )
    else:
        rules.append(
            (
                "Цены индивидуальных заявок",
                (
                    "Для ожидающих заявок BUY округляется вниз до шага биржи, SELL — вверх. "
                    if immediate_seed
                    else "Цена BUY округляется вниз до шага биржи, SELL — вверх. "
                )
                + "BUY исполняется строго ниже лимита, SELL — строго выше. "
                "При равенстве заявка ждёт. Сделка учитывается по цене заявки.",
            )
        )
    if "step_pct" in parameters and "grid_depth_pct" in parameters:
        step = _number(parameters["step_pct"])
        floor = _number(parameters["grid_depth_pct"])
        entry = _number(Decimal(parameters.get("first_buy_distance_half_v1", 0)) / 2)
        first_buy = f"Первый BUY — на {entry if entry != '0' else step}% ниже основы. "
        if immediate_seed:
            first_buy = (
                "Первый минимальный лот покупается сразу по первой наблюдаемой цене "
                "лимитной заявкой с округлением цены вверх до шага биржи. "
                "Цена этого исполнения задаёт основу сетки. "
            )
        if week := parameters.get("weekly_first_buy_v1"):
            ordinary = _number(Decimal(week["ordinary_half"]) / 2)
            falling = _number(Decimal(week["fall_half"]) / 2)
            fall_pct = _number(Decimal(week["fall_bps"]) / 100)
            if ordinary == falling:
                weekly = f"{ordinary}%, в том числе при падении за неделю от {fall_pct}%. "
            else:
                weekly = (
                    f"{ordinary}% в обычном режиме и {falling}% при падении за неделю "
                    f"от {fall_pct}%. "
                )
            first_buy = (
                f"Первый BUY — на {entry}% ниже основы. При наличии 168 последовательных "
                f"завершённых часовых изменений цены отступ составляет {weekly}"
                "Учитываются доступные цены до даты старта. "
            )
        rules.append(
            (
                "Сетка BUY",
                (
                    ""
                    if immediate_seed
                    else "Первая цена пары в прогоне — основа сетки. Вход — по первому BUY. "
                )
                + first_buy
                + f"Далее действует исходная геометрическая сетка с шагом {step}% и глубиной "
                f"{floor}% от основы. Округлённые уровни должны быть строго ниже предыдущего BUY "
                "и в пределах глубины. За одну точку возможны несколько BUY.",
            )
        )
    tier = parameters.get("position_tier_tp_v1")
    if "tp_pct" in parameters:
        base_tp = _number(parameters["tp_pct"])
        tier_text = (
            f" С покупки №{tier['after_buys']} обычный TP составляет "
            f"{_number(Decimal(tier['tp_half']) / 2)}%."
            if tier
            else ""
        )
        rules.append(
            (
                "Обычный TP монеты",
                f"Один SELL на всю позицию. Цель — на {base_tp}% выше средневзвешенной "
                "цены покупки. После каждой докупки цена SELL пересчитывается." + tier_text,
            )
        )
    if parameters.get("stale_first_buy_only_first_entry_v1") and all(
        key in parameters
        for key in (
            "stale_initial_position_tp_pct",
            "stale_first_buy_age_days",
            "stale_first_buy_depth_pct",
        )
    ):
        special = _number(parameters["stale_initial_position_tp_pct"])
        age = parameters["stale_first_buy_age_days"]
        depth = _number(parameters["stale_first_buy_depth_pct"])
        if strict_crossing:
            reprice = (
                f"При пересечении самого первого BUY пары через {age} суток ожидания или позже "
                f"действует меньшая из двух цен — текущий лимит и уровень на {depth}% ниже "
                "основы после округления. "
            )
            special_condition = (
                "Если этот BUY исполнился ниже первого стандартного уровня после округления, "
                f"TP всей позиции — {special}% выше средней цены, в том числе при прежнем "
                "лимите BUY."
            )
        else:
            reprice = (
                f"Если первый BUY пары пересечён через {age} суток ожидания или позже, "
                f"его переносят на {depth}% ниже основы. "
            )
            special_condition = (
                "При исполнении ниже первого стандартного уровня после округления "
                f"TP всей позиции — {special}% выше средней цены."
            )
        priority = (
            f" Особый TP сохраняет приоритет с покупки №{tier['after_buys']}."
            if tier
            else " Особый TP сохраняется при докупках."
        )
        rules.append(
            (
                "Первый вход после долгого ожидания",
                reprice + special_condition + priority,
            )
        )
    if holding := parameters.get("holding_tp_cap_v1"):
        take = _number(Decimal(holding["tp_half"]) / 2)
        rules.append(
            (
                "TP по возрасту позиции",
                f"Через {holding['days']} суток от первой покупки предел для обычного "
                f"и особого TP — {take}% выше средней цены. Сначала проверяется прежний SELL. "
                "Более низкий допустимый лимит действует со следующей точки.",
            )
        )
    if parameters.get("first_coin_tp_unlock_v1") and parameters.get(
        "first_coin_tp_sample_age_at_entry"
    ):
        age = parameters["first_coin_tp_unlock_age_days"]
        rules.append(
            (
                "Докупки молодой пары",
                f"Если при входе паре меньше {age} суток по архиву и индивидуального SELL "
                "по TP ещё не было, на всю позицию разрешён один BUY. После общего TP "
                "возраст и право на докупки проверяются при следующем входе.",
            )
        )
    if parameters.get("slow_third_buy_cap_v1"):
        late = parameters["slow_third_buy_days"]
        pause = parameters.get("slow_third_buy_pause_days")
        action = (
            f"докупки приостанавливаются на {pause} сут."
            if pause is not None
            else "докупки блокируются до закрытия позиции."
        )
        rules.append(
            (
                "Поздняя третья покупка",
                f"Если третья покупка исполнилась через {late} сут. или позже после первой, "
                f"{action} SELL по TP продолжает действовать.",
            )
        )
    if "exchange_tp_pct" in parameters and "global_tp_pct" in parameters:
        venue = _number(parameters["exchange_tp_pct"])
        global_tp = _number(parameters["global_tp_pct"])
        mature = parameters.get("mature_global_tp_v1")
        target = f"Глобальная цель — {global_tp}%."
        if mature:
            reduced = _number(mature["tp_pct"])
            target = (
                f"Глобальный TP — {global_tp}%, через {mature['days']} суток цикла — {reduced}%."
                if mature["days"]
                else f"Глобальный TP — {reduced}% с начала цикла (базовый порог {global_tp}%)."
            )
        rules.append(
            (
                "TP биржи и портфеля",
                f"{target} Биржевой TP — {venue}% на каждой бирже. В каждой общей точке после "
                "сделок монет проверяется портфель. При отсутствии глобального сигнала "
                "проверяются биржи. Для сигнала нужны текущие цены всех открытых позиций "
                "области выхода. Сигнал срабатывает, когда чистый результат цикла достигает "
                "заданного процента от пика spent. В результате учтены закрытые сделки, "
                "оценка открытых позиций и все комиссии, включая предполагаемые за SELL. "
                "Пик spent — без комиссий."
                + (
                    "\n\nВыход ставит фиксированные LIMIT SELL по текущим ценам с учётом "
                    "шага и минимумов. Исполнение ждёт последующего пересечения вверх. "
                    "Покупки в области выхода приостановлены до полного закрытия. "
                    "Глобальный выход сохраняет уже выставленные биржевые лимиты."
                    if limit_orders
                    else " Позиции закрываются по этим ценам."
                ),
            )
        )
        rules.append(
            (
                "Новый цикл и конец периода",
                "После завершения биржевого выхода сбрасывается его цикл, после глобального — "
                "все циклы. "
                + (
                    "После общего выхода каждая пара этой области, включая ранее пустые, "
                    "снова покупает минимальный лот на следующей доступной точке цены. "
                    "После индивидуального TP следующий BUY стоит на шаг ниже цены продажи. "
                    if immediate_seed
                    else "Новая сетка строится от цены исполненного SELL. "
                    "Пары без позиции сохраняют сетки. "
                )
                + "Продажи происходят только по TP. Остаток на конец прогона остаётся "
                "открытым и оценивается по последней цене.",
            )
        )
    return rules
