"""What to tell someone before they pay: budget, bills and whether this payee looks familiar."""
import re
from datetime import datetime
from statistics import median

import ledger
import planner
from notifications import PERIODS, rupees
from payees import payee_key, suggest_category
from receipt_ocr import categorise

LEVELS = ["ok", "careful", "stop"]
UNUSUAL_TIMES, UNUSUAL_RUPEES = 3, 50
NO_MONEY = "Not enough money"

# Merchant category codes printed inside shop QRs (ISO 18245)
MERCHANT_CODES = {
    "Food": {"5411", "5412", "5422", "5441", "5451", "5462", "5499", "5811", "5812", "5813", "5814"},
    "Transport": {"4111", "4112", "4121", "4131", "4789", "5541", "5542", "5172", "7523"},
    "Utilities": {"4812", "4814", "4816", "4899", "4900"},
    "Entertainment": {"7829", "7832", "7841", "7922", "7929", "7991", "7996"},
    "Shopping": {"5311", "5399", "5611", "5621", "5651", "5661", "5691", "5699", "5712", "5732", "5942", "5943", "5977"},
}


def clean_upi_id(value):
    """Return a UPI ID such as shop@bank in small letters, "" when empty, or raise ValueError."""
    upi_id = str(value or "").strip().lower()
    if upi_id and not re.fullmatch(r"[a-z0-9._-]{1,100}@[a-z0-9.-]{2,64}", upi_id):
        raise ValueError("That QR does not have a valid UPI ID.")
    return upi_id


def check(payee, amount, transactions, settings, now=None, regret=None):
    """
    payee: {"upi_id", "name", "mc", "category"}; amount may be 0 while it is still being typed. Without a scan, upi_id is "".
    regret(name, category) returns a sentence about payments like this one that they regretted, or None.
    Returns the name and category to fill in, the most serious level, and messages with the most serious first.
    """
    now = now or datetime.now(ledger.IST)
    today, messages = now.strftime("%Y-%m-%d"), []

    def say(level, text, url=None, word=None, account=False, budget=True, personal=False):
        # budget: about what they can afford. Only those warnings make "Not now" count as money not spent
        messages.append({"level": level, "text": text, "url": url, "word": word, "account": account, "budget": budget, "personal": personal})

    paid = [t for t in ledger.oldest_first(transactions) if t["payment_type"] == "debit"]
    same_id = [t for t in paid if t["upi_id"] and t["upi_id"] == payee["upi_id"]]
    name = payee["name"] or (same_id[-1]["name"] if same_id else "")
    same_name = [t for t in paid if payee_key(name) and payee_key(t["name"]) == payee_key(name)]
    category = payee["category"] or choose_category(name, payee, same_id, settings, paid)
    before = [t for t in paid if t in same_id or t in same_name]

    other_ids = {t["upi_id"] for t in same_name if t["upi_id"]} - {payee["upi_id"]}
    if before and not same_id and other_ids:
        say("careful", f"You paid {name} before with a different UPI ID. Shops do change QRs, but check that this one is theirs.", budget=False)
    if amount and before:
        usual = median(t["amount"] for t in before[-10:])
        count = f"{len(before)} time{'' if len(before) == 1 else 's'}"
        if len(before) >= 3 and amount >= usual * UNUSUAL_TIMES and amount - usual >= UNUSUAL_RUPEES:
            say("careful", f"You have paid here {count}, usually {rupees(usual)}. This is {amount / usual:.0f} times that.")
        else:
            say("ok", f"You have paid here {count}, usually {rupees(usual)}.")
        again = next((t for t in reversed(before) if t["date"] == today and abs(t["amount"] - amount) < 0.005), None)
        if again:
            say("careful", f"You already saved {rupees(amount)} to {again['name']} today at {again['time']}.", budget=False)
    if amount:
        check_budget(say, dict(payee, name=name or "This payment", category=category), amount, transactions, settings, now)
    feeling = regret(name, category) if amount and regret else None
    if feeling:  # after the budget: the page always shows this line, but only the first of the others
        say("careful", feeling, "/worth", word="Think again", personal=True)
    if not before and payee["upi_id"]:  # last, because a budget warning says more about this payment
        say("careful", "You have no earlier payment to this UPI ID here. Check the name in PhonePe before you enter your PIN.", budget=False)

    in_account = ledger.account(transactions, ledger.real_balance(settings), ledger.savings_moves(settings))
    messages.sort(key=lambda m: -LEVELS.index(m["level"]))
    return {"name": name, "category": category, "level": messages[0]["level"] if messages else "ok", "messages": messages,
            # Money that was never there was not saved by saying no
            "warned": any(m["budget"] and m["level"] != "ok" for m in messages) and not any(m["word"] == NO_MONEY for m in messages),
            "in_account": ledger.available(transactions, settings),
            "balance_at": in_account["at"] if in_account else ""}


def choose_category(name, payee, same_id, settings, paid):
    by_name = suggest_category(name, settings.get("category_rules"), paid)[0]
    if by_name:
        return by_name
    if same_id:
        return same_id[-1]["payee_type"]
    by_code = next((category for category, codes in MERCHANT_CODES.items() if payee["mc"] in codes), None)
    return by_code or categorise(name)


def check_budget(say, payee, amount, transactions, settings, now):
    """Work everything out twice, without and with this payment, so bills and limits follow the same rules as the Plan page."""
    this = {"id": None, "name": payee["name"], "amount": amount, "payment_type": "debit", "payee_type": payee["category"],
            "date": now.strftime("%Y-%m-%d"), "time": now.strftime("%H:%M"), "utr": "", "upi_id": payee["upi_id"]}
    real = ledger.real_balance(settings)
    if real:
        this["after_balance"] = real["at"]  # it has not been paid yet, so it always comes after the balance
    after = [*transactions, this]

    left = ledger.account(after, real, ledger.savings_moves(settings))
    if left and left["now"] < 0:
        say("stop", f"You have about {rupees(max(0, left['now'] + amount))} in your account, so PhonePe cannot pay this. If you have more, update your balance.", word=NO_MONEY)
    elif left:
        say("careful" if left["now"] < amount else "ok", f"About {rupees(left['now'])} left in your account after this.", "/dashboard", account=True)

    else:
        most = ledger.available(transactions, settings)
        if most is not None and amount > most:
            say("stop", f"{f'Your entries add up to {rupees(most)}' if most > 0 else 'Your entries show no money left'}, so you cannot pay {rupees(amount)}. "
                        "If your account has more, set your real balance.", word=NO_MONEY)

    limits = [limit for limit in ledger.limits_in_use(after, settings, now) if limit["category"] in ("all", payee["category"])]
    for limit in limits:
        period, room = PERIODS.get(limit["type"], "this month"), limit["limit"] - limit["current"]
        if room < 0:
            had = room + amount
            say("stop", f"{limit['name']}: this goes {rupees(room)} over your {rupees(limit['limit'])} limit for {period}."
                if had > 0 else f"{limit['name']}: you are already over your {rupees(limit['limit'])} limit for {period}.", "/settings#alerts")
        else:
            say("careful" if limit["percentage"] >= 80 else "ok", f"{limit['name']}: {rupees(room)} left for {period} after this.", "/settings#alerts")

    plan, then = planner.make_plan(transactions, settings, now), planner.make_plan(after, settings, now)
    safe, next_safe = plan["safe"], then["safe"]
    if not safe["ready"]:
        if not limits and not left:
            say("careful", "No budget is set, so this cannot be checked. Add the money you have for this month to get warnings.", "/plan", budget=False)
        return
    usual = safe["source"] == "usual"
    put_away = max(0, ledger.moved(ledger.savings_moves(settings), now.strftime("%Y-%m")))
    to_save = max(0, next_safe["goal"] - put_away)  # kept aside for the goal, but not moved yet
    covered = left and left["now"] >= next_safe["bills"]
    if next_safe["short"] and not usual and next_safe["short"] <= to_save:
        can_save = to_save - next_safe["short"]
        if left:
            can_save = max(0, min(can_save, left["now"]))
        say("careful", f"After this you can save {rupees(can_save)} more this month. Your goal still needs {rupees(to_save)}.", "/plan")
    elif next_safe["short"] and safe["source"] == "income" and covered:
        # The account is known to have the money, so this is worth saying but is no reason to stop
        say("careful", f"Spending and bills this month are now {rupees(next_safe['short'] - to_save)} more than the money that came in.", "/plan")
    elif next_safe["short"]:
        over = f"{rupees(next_safe['short'])} {'more than you spend in a usual month' if usual else 'past the money you have this month, after bills and savings'}"
        say("careful" if usual else "stop", f"{'You are already over. This' if safe['short'] else 'This'} takes you {over}.", "/plan")
    elif next_safe["left"] < 0:
        say("careful", f"This is {rupees(next_safe['left'])} more than {'you usually have' if usual else 'is safe'} for today. The month is still fine if you spend less after this.", "/plan")
    else:
        say("ok", f"{rupees(next_safe['left'])} left for today after this{', to match your usual month' if usual else ''}.", "/plan")

    soon = [b for b in then["bills"] if not b["late"] and (datetime.fromisoformat(b["due"]).date() - now.date()).days <= 5]
    if soon and payee_key(payee["name"]) != payee_key(soon[0]["name"]):
        days = (datetime.fromisoformat(soon[0]["due"]).date() - now.date()).days
        when = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"
        say("ok", f"{soon[0]['name']} ({rupees(soon[0]['amount'])}) is due {when}.", "/plan")
