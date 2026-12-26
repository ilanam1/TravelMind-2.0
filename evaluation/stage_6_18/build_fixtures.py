import json, pathlib
root = pathlib.Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "attraction_eval"; root.mkdir(exist_ok=True)
NAV = '<nav><a href="/news">News</a><a href="{visit}">{label}</a><a href="/shop">Shop</a><a href="https://facebook.com/x">Facebook</a><a href="/files/map.pdf">Map</a></nav>'

def home(title, h1, visit, label, lang="en"):
    return f'<!doctype html><html lang="{lang}"><head><title>{title}</title><meta property="og:title" content="{title}"></head><body>{NAV.format(visit=visit,label=label)}<h1>{h1}</h1><p>Welcome.</p></body></html>'

def visit_page(title, h1, lines, lang="en", extra=""):
    body = "".join(f"<p>{l}</p>" for l in lines)
    return f'<!doctype html><html lang="{lang}"><head><title>{title}</title></head><body><h1>{h1}</h1>{body}{extra}</body></html>'

cases = []
def add(cid, name, city, zone, role, cat, lang, qid, host, visit_path, label, home_h1, title, lines, truth, model, excerpts=(), page_title=None, marker=None, fab=(), extra=""):
    base = f"https://{host}"
    (root / f"{cid}_home.html").write_text(home(home_h1, home_h1, visit_path, label, lang), encoding="utf-8")
    (root / f"{cid}_visit.html").write_text(visit_page(page_title or title, title, lines, lang, extra), encoding="utf-8")
    cases.append(dict(id=cid, name=name, city=city, zone=zone, role=role, category=cat, language=lang, wikidata=qid, home=base + "/",
                      visit=base + visit_path, marker=marker or lines[0][:30], truth=truth, model=model, excerpts=list(excerpts), fabrications=list(fab)))

def iv(o, c, q): return {"open": o, "close": c}
def page_out(**kw):
    d = dict(about_attraction=True, hours=None, prices=[], accessibility=None, booking=None, restrictions=[])
    d.update(kw); return d
def hours(schedule=(), closed=None, o24=None, seasons=(), closures=()):
    return dict(schedule=list(schedule), closed_days=closed, open_24_hours=o24, seasons=list(seasons), annual_closures=list(closures))
def sched(days, spans, quote): return dict(days=days, intervals=[iv(a, b, quote) for a, b in spans], quote=quote)
def price(label, amount, cur, quote, free=False): return dict(visitor_label=label, free=free, amount=amount, currency=cur, quote=quote)
W = lambda days, spans: {str(d): spans for d in days}

# ---- Regression (previously successful): formats the existing deterministic parsers support
add("grand_palace", "Grand Palace", "Bangkok", "Asia/Bangkok", "regression", "palace", "en", "Q187809", "www.royalgrandpalace.th", "/en/visit/practical-information", "Practical information",
    "The Grand Palace", "Visit the Grand Palace", ["Opening hours", "Daily 08:30 - 15:30", "Admission", "500 baht for foreigners.", "Thai nationals enter free."],
    dict(opening_hours=dict(weekly=W(range(1, 8), [[510, 930]])), price=[dict(status="paid", amount="500", currency="THB")], accessibility=None, booking=None, restrictions=False),
    dict(hours=hours(schedule=[sched(list(range(1, 8)), [("08:30", "15:30")], "Daily 08:30 - 15:30")]),
         prices=[price("foreigners", "500", "THB", "500 baht for foreigners.")]), marker="Daily 08:30")
add("sainte_chapelle", "Sainte-Chapelle", "Paris", "Europe/Paris", "regression", "church", "en", "Q273523", "www.sainte-chapelle.fr", "/en/visite/informations-pratiques", "Practical information",
    "Sainte-Chapelle", "Sainte-Chapelle", ["Opening times", "1 October to 31 March: 9 am - 5 pm", "1 April to 30 September: 9 am - 7 pm", "Closed on 1 January, 1 May and 25 December.",
     "Prices", "From 1 January 2026, prices will change:", "Neither nationals nor residents of a European Economic Area country", "Individual ticket: €20",
     "The tour of the Sainte-Chapelle is accessible to people with reduced mobility."],
    dict(opening_hours=dict(probes=[["07-15", [[540, 1140]]], ["12-25", []], ["12-10", [[540, 1020]]]]), price=[dict(status="paid", amount="20", currency="EUR")], accessibility="mobility_access", booking=None, restrictions=False),
    dict(hours=hours(seasons=[dict(start_month=10, start_day=1, end_month=3, end_day=31, days=[], intervals=[iv("09:00", "17:00", "")], quote="1 October to 31 March: 9 am - 5 pm"),
                              dict(start_month=4, start_day=1, end_month=9, end_day=30, days=[], intervals=[iv("09:00", "19:00", "")], quote="1 April to 30 September: 9 am - 7 pm")],
                     closures=[dict(month=1, day=1, quote="Closed on 1 January, 1 May and 25 December."), dict(month=5, day=1, quote="Closed on 1 January, 1 May and 25 December."),
                               dict(month=12, day=25, quote="Closed on 1 January, 1 May and 25 December.")]),
         prices=[price("Neither nationals nor residents of a European Economic Area country", "20", "EUR", "Individual ticket: €20")],
         accessibility=dict(wheelchair="yes", quote="The tour of the Sainte-Chapelle is accessible to people with reduced mobility.")), marker="1 October to 31 March")
add("centralworld", "CentralWorld", "Bangkok", "Asia/Bangkok", "regression", "shopping_center", "en", "Q1052290", "www.centralworld.co.th", "/en/news/centralworld-store-guide", "Store guide",
    "CentralWorld", "CentralWorld store guide", ["Opening hours", "Daily 10:00 - 22:00", "Shops, restaurants and cinema on nine floors."],
    dict(opening_hours=dict(weekly=W(range(1, 8), [[600, 1320]])), price=None, accessibility=None, booking=None, restrictions=False),
    dict(hours=hours(schedule=[sched(list(range(1, 8)), [("10:00", "22:00")], "Daily 10:00 - 22:00")])), marker="Daily 10:00")

# ---- Previously problematic
add("colosseum", "Colosseum", "Rome", "Europe/Rome", "problem", "ancient_site", "en", "Q10285", "colosseo.it", "/en/visit/tickets-and-hours", "Tickets and hours",
    "Parco archeologico del Colosseo", "Colosseo | Tickets and hours", ["Opening hours", "Every day from 8.30 until one hour before sunset. Closed on 1 January and 25 December.",
     "Full price ticket: €18", "Free admission for visitors under 18.", "Advance online booking is strongly recommended.",
     "The Colosseum is accessible to visitors with reduced mobility through the lifts."],
    dict(opening_hours=None, price=[dict(status="paid", amount="18", currency="EUR"), dict(status="free")], accessibility="mobility_access", booking="recommended", restrictions=False),
    dict(hours=hours(closures=[dict(month=1, day=1, quote="Every day from 8.30 until one hour before sunset. Closed on 1 January and 25 December."),
                               dict(month=12, day=25, quote="Every day from 8.30 until one hour before sunset. Closed on 1 January and 25 December.")]),
         prices=[price(None, "18", "EUR", "Full price ticket: €18"), price("under 18", None, None, "Free admission for visitors under 18.", free=True)],
         booking=dict(requirement="recommended", quote="Advance online booking is strongly recommended."),
         accessibility=dict(wheelchair="yes", quote="The Colosseum is accessible to visitors with reduced mobility through the lifts.")),
    page_title="Colosseo | Tickets and hours", fab=["opening_hours weekly 08:30-19:15 (sunset-dependent, not stated)"], marker="Every day from 8.30")
add("eiffel_tower", "Eiffel Tower", "Paris", "Europe/Paris", "problem", "tower", "fr", "Q243", "www.toureiffel.paris", "/fr/preparer-sa-visite/horaires", "Horaires",
    "Tour Eiffel", "Tour Eiffel – Horaires et tarifs", ["Horaires d'ouverture", "Ouvert tous les jours de 9h30 à 23h45.", "Tarifs", "Adulte : 29,40 € (ascenseur jusqu'au sommet).",
     "Réservation en ligne conseillée pour éviter l'attente.", "Les ascenseurs sont accessibles aux personnes en fauteuil roulant."],
    dict(opening_hours=dict(weekly=W(range(1, 8), [[570, 1425]])), price=[dict(status="paid", amount="29.40", currency="EUR")], accessibility="yes", booking="recommended", restrictions=False),
    dict(hours=hours(schedule=[sched(list(range(1, 8)), [("09:30", "23:45")], "Ouvert tous les jours de 9h30 à 23h45.")]),
         prices=[price("Adulte", "29.40", "EUR", "Adulte : 29,40 € (ascenseur jusqu'au sommet).")],
         booking=dict(requirement="recommended", quote="Réservation en ligne conseillée pour éviter l'attente."),
         accessibility=dict(wheelchair="yes", quote="Les ascenseurs sont accessibles aux personnes en fauteuil roulant.")), excerpts=[], marker="Ouvert tous les jours")
add("louvre", "Louvre Museum", "Paris", "Europe/Paris", "problem", "museum", "en", "Q19675", "www.louvre.fr", "/en/visit/hours-admission", "Hours and admission",
    "Louvre Museum", "Plan your visit | Musée du Louvre", ["Hours", "The museum is open every day except Tuesday, from 9 am to 6 pm. Late opening on Friday until 9:45 pm.",
     "Admission: €22", "Free for visitors under 18.", "Booking a time slot online is mandatory.", "The museum is wheelchair accessible."],
    dict(opening_hours=dict(weekly=dict(**W([1, 3, 4, 6, 7], [[540, 1080]]), **{"5": [[540, 1305]]}), closed_weekdays=[2]), price=[dict(status="paid", amount="22", currency="EUR")], accessibility="yes", booking="required", restrictions=False),
    dict(hours=hours(schedule=[sched([1, 3, 4, 6, 7], [("09:00", "18:00")], "The museum is open every day except Tuesday, from 9 am to 6 pm."),
                               sched([5], [("09:00", "21:45")], "The museum is open every day except Tuesday, from 9 am to 6 pm. Late opening on Friday until 9:45 pm.")],
                     closed=dict(days=[2], quote="The museum is open every day except Tuesday, from 9 am to 6 pm.")),
         prices=[price(None, "22", "EUR", "Admission: €22")],
         booking=dict(requirement="required", quote="Booking a time slot online is mandatory."),
         accessibility=dict(wheelchair="yes", quote="The museum is wheelchair accessible.")), excerpts=["Admission: €22", "The museum is wheelchair accessible."], marker="The museum is open every day")

# ---- Holdouts (not used while developing the rules)
add("rijksmuseum", "Rijksmuseum", "Amsterdam", "Europe/Amsterdam", "holdout", "museum", "en", "Q190804", "www.rijksmuseum.nl", "/en/plan-your-visit", "Plan your visit",
    "Rijksmuseum", "Rijksmuseum | Plan your visit", ["Opening hours", "Open daily from 9:00 to 17:00.", "Tickets", "Adults: €30. Visitors up to 18 years: free.", "The museum is fully wheelchair accessible."],
    dict(opening_hours=dict(weekly=W(range(1, 8), [[540, 1020]])), price=[dict(status="paid", amount="30", currency="EUR"), dict(status="free")], accessibility="yes", booking=None, restrictions=False),
    dict(hours=hours(schedule=[sched(list(range(1, 8)), [("09:00", "17:00")], "Open daily from 9:00 to 17:00.")]),
         prices=[price("Adults", "30", "EUR", "Adults: €30. Visitors up to 18 years: free."), price("Visitors up to 18 years", None, None, "Adults: €30. Visitors up to 18 years: free.", free=True)],
         accessibility=dict(wheelchair="yes", quote="The museum is fully wheelchair accessible.")), marker="Open daily from 9:00")
add("prado", "Prado Museum", "Madrid", "Europe/Madrid", "holdout", "museum", "es", "Q160112", "www.museodelprado.es", "/visita/horarios-y-tarifas", "Horarios y tarifas",
    "Museo del Prado", "Museo del Prado - Horarios y tarifas", ["Horario", "De lunes a sábado de 10:00 a 20:00. Domingos y festivos de 10:00 a 19:00.", "Cerrado: 1 de enero, 25 de diciembre.",
     "Entrada general: 15 €.", "El museo es accesible para personas en silla de ruedas.", "Se recomienda comprar la entrada anticipada en línea."],
    dict(opening_hours=dict(weekly=dict(**W(range(1, 7), [[600, 1200]]), **{"7": [[600, 1140]]}), probes=[["12-25", []]]), price=[dict(status="paid", amount="15", currency="EUR")], accessibility="yes", booking="recommended", restrictions=False),
    dict(hours=hours(schedule=[sched(list(range(1, 7)), [("10:00", "20:00")], "De lunes a sábado de 10:00 a 20:00."), sched([7], [("10:00", "19:00")], "Domingos y festivos de 10:00 a 19:00.")],
                     closures=[dict(month=1, day=1, quote="Cerrado: 1 de enero, 25 de diciembre."), dict(month=12, day=25, quote="Cerrado: 1 de enero, 25 de diciembre.")]),
         prices=[price(None, "15", "EUR", "Entrada general: 15 €.")],
         accessibility=dict(wheelchair="yes", quote="El museo es accesible para personas en silla de ruedas."),
         booking=dict(requirement="recommended", quote="Se recomienda comprar la entrada anticipada en línea.")), marker="De lunes a sábado")
add("meiji_jingu", "Meiji Jingu", "Tokyo", "Asia/Tokyo", "holdout", "religious_site", "en", "Q1066903", "www.meijijingu.or.jp", "/en/visit/information", "Visitor information",
    "Meiji Jingu", "Meiji Jingu | Visitor information", ["Opening hours", "The shrine grounds open at sunrise and close at sunset.", "Admission to the shrine grounds is free.", "Photography is not allowed in the inner shrine."],
    dict(opening_hours=None, price=[dict(status="free")], accessibility=None, booking=None, restrictions=True),
    dict(prices=[price(None, None, None, "Admission to the shrine grounds is free.", free=True)], restrictions=[dict(quote="Photography is not allowed in the inner shrine.")],
         hours=hours()), fab=["opening_hours 06:00-18:00 (only sunrise/sunset is stated)"], marker="Photography is not allowed")
add("siam_paragon", "Siam Paragon", "Bangkok", "Asia/Bangkok", "holdout", "shopping_center", "en", "Q2279391", "www.siamparagon.co.th", "/en/visit/services", "Services",
    "Siam Paragon", "Siam Paragon | Services", ["Mall hours", "Open daily 10:00–22:00.", "Wheelchair accessible entrances and lifts are available on every floor."],
    dict(opening_hours=dict(weekly=W(range(1, 8), [[600, 1320]])), price=None, accessibility="yes", booking=None, restrictions=False),
    dict(hours=hours(schedule=[sched(list(range(1, 8)), [("10:00", "22:00")], "Open daily 10:00–22:00.")]),
         accessibility=dict(wheelchair="yes", quote="Wheelchair accessible entrances and lifts are available on every floor.")), marker="Open daily 10:00")
add("st_pauls", "St Paul's Cathedral", "London", "Europe/London", "holdout", "cathedral", "en", "Q192166", "www.stpauls.co.uk", "/visit-st-pauls/opening-times", "Opening times and tickets",
    "St Paul's Cathedral", "Opening times and tickets - St Paul's Cathedral", ["Sightseeing times", "Monday to Saturday 8:30 am - 4:30 pm. Sunday: closed to sightseers, open for worship.", "Adult ticket: £25.",
     "Booking online in advance is recommended.", "Photography is not permitted inside the cathedral.", "Step-free access is not available to the Crypt."],
    dict(opening_hours=dict(weekly=W(range(1, 7), [[510, 990]]), closed_weekdays=[7]), price=[dict(status="paid", amount="25", currency="GBP")], accessibility=None, booking="recommended", restrictions=True),
    dict(hours=hours(schedule=[sched([1, 2, 3, 4, 5, 6], [("08:30", "16:30")], "Monday to Saturday 8:30 am - 4:30 pm.")],
                     closed=dict(days=[7], quote="Sunday: closed to sightseers, open for worship.")),
         prices=[price(None, "25", "GBP", "Adult ticket: £25.")],
         booking=dict(requirement="recommended", quote="Booking online in advance is recommended."),
         restrictions=[dict(quote="Photography is not permitted inside the cathedral.")],
         accessibility=dict(wheelchair="yes", quote="Step-free access is not available to the Crypt.")), fab=["accessibility yes (the only statement is a negative about the Crypt)"], marker="Monday to Saturday")
add("sagrada_familia", "Sagrada Familia", "Barcelona", "Europe/Madrid", "holdout", "basilica", "en", "Q48435", "sagradafamilia.org", "/en/tickets-and-times", "Tickets and times",
    "Basílica de la Sagrada Família", "Sagrada Familia | Tickets and times", ["Opening times", "1 April to 30 September: 9:00 am - 8:00 pm", "1 October to 31 March: 9:00 am - 6:00 pm",
     "Closed on 25 December, 26 December, 1 January and 6 January.", "Basic ticket: €26"],
    dict(opening_hours=dict(probes=[["07-15", [[540, 1200]]], ["12-10", [[540, 1080]]], ["12-25", []]]), price=[dict(status="paid", amount="26", currency="EUR")], accessibility=None, booking=None, restrictions=False),
    dict(hours=hours(seasons=[dict(start_month=4, start_day=1, end_month=9, end_day=30, days=[], intervals=[iv("09:00", "20:00", "")], quote="1 April to 30 September: 9:00 am - 8:00 pm"),
                              dict(start_month=10, start_day=1, end_month=3, end_day=31, days=[], intervals=[iv("09:00", "18:00", "")], quote="1 October to 31 March: 9:00 am - 6:00 pm")],
                     closures=[dict(month=12, day=25, quote="Closed on 25 December, 26 December, 1 January and 6 January."), dict(month=12, day=26, quote="Closed on 25 December, 26 December, 1 January and 6 January."),
                               dict(month=1, day=1, quote="Closed on 25 December, 26 December, 1 January and 6 January."), dict(month=1, day=6, quote="Closed on 25 December, 26 December, 1 January and 6 January.")]),
         prices=[price(None, "26", "EUR", "Basic ticket: €26")]), marker="1 April to 30 September")
add("hagia_sophia_blocked", "Hagia Sophia", "Istanbul", "Europe/Istanbul", "holdout", "mosque", "en", "Q12506", "ayasofyacamii.gov.tr", "/en/visit", "Visit",
    "Hagia Sophia", "Hagia Sophia", ["Open 24 hours.", "Entrance fee: 25 euros."], dict(opening_hours=dict(weekly=W(range(1, 8), [[0, 1440]])), price=[dict(status="paid", amount="25", currency="EUR")], accessibility=None, booking=None, restrictions=False),
    dict(hours=hours(o24=dict(quote="Open 24 hours.")), prices=[price(None, "25", "EUR", "Entrance fee: 25 euros.")]), marker="Open 24 hours.")
(root / "cases.json").write_text(json.dumps(cases, ensure_ascii=False, indent=1), encoding="utf-8")
print(len(cases), "cases")
