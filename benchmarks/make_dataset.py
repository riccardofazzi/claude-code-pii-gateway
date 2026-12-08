"""Builds benchmarks/dataset.jsonl deterministically.

Two sources:
  * templates with <<SLOT>> placeholders, filled with seeded fake values (each template is rendered twice);
  * a small hand-written set using inline markup [[TYPE:value]].
Gold spans are computed while the text is assembled, so offsets are exact.
All data is fake: example.com/example.org emails, reserved 555-01xx style phones, random fiscal codes,
VAT numbers, IBANs and cards that only satisfy the checksums.

Usage: python benchmarks/make_dataset.py
"""

from __future__ import annotations

import json
import random
import re
import string
from pathlib import Path

OUT = Path(__file__).with_name("dataset.jsonl")

FIRST_IT = ["Marco", "Giulia", "Luca", "Francesca", "Alessandro", "Chiara", "Matteo", "Sara", "Davide", "Elena",
            "Stefano", "Martina", "Andrea", "Valentina", "Simone", "Federica", "Giorgio", "Paola", "Fabio", "Silvia",
            "Enrico", "Laura", "Riccardo", "Ilaria", "Tommaso", "Beatrice", "Claudio", "Monica", "Nicola", "Roberta"]
LAST_IT = ["Rossi", "Bianchi", "Ferrari", "Esposito", "Romano", "Colombo", "Ricci", "Marino", "Greco", "Bruno",
           "Gallo", "Conti", "De Luca", "Mancini", "Costa", "Giordano", "Rizzo", "Lombardi", "Moretti", "Barbieri",
           "Fontana", "Santoro", "Mariani", "Rinaldi", "Caruso", "Ferrara", "Galli", "Martini", "Leone", "Longo"]
FIRST_EN = ["James", "Emily", "Michael", "Sophie", "Daniel", "Olivia", "Thomas", "Hannah", "Robert", "Grace",
            "William", "Charlotte", "Henry", "Megan", "Samuel", "Rachel", "George", "Natalie", "Peter", "Laura",
            "Oliver", "Jessica", "Adam", "Amelia", "Jack", "Victoria", "Ethan", "Claire", "Ryan", "Isabel"]
LAST_EN = ["Smith", "Johnson", "Brown", "Taylor", "Wilson", "Davies", "Evans", "Thomas", "Roberts", "Walker",
           "Wright", "Robinson", "Thompson", "White", "Hughes", "Edwards", "Green", "Hall", "Wood", "Harris",
           "Clarke", "Jackson", "Turner", "Hill", "Moore", "Cooper", "Ward", "Morgan", "Bell", "Murphy"]
CITY_IT = ["Milano", "Torino", "Bologna", "Firenze", "Napoli", "Verona", "Padova", "Genova", "Bari", "Perugia",
           "Brescia", "Trieste", "Parma", "Modena", "Cagliari", "Lecce", "Bergamo", "Ancona"]
CITY_EN = ["London", "Manchester", "Leeds", "Bristol", "Boston", "Denver", "Seattle", "Austin", "Glasgow", "Dublin",
           "Toronto", "Portland", "Chicago", "Edinburgh", "Sheffield", "Oxford"]
STREET_IT = ["Via Garibaldi", "Via Roma", "Corso Vittorio Emanuele", "Via Mazzini", "Piazza Dante", "Via Verdi",
             "Viale dei Mille", "Via Manzoni", "Via San Marco", "Via Cavour"]
STREET_EN = ["Baker Street", "Elm Road", "Maple Avenue", "Church Lane", "High Street", "Park Road", "Oak Drive",
             "Station Road", "Victoria Street", "Mill Lane"]
HEALTH_IT = ["diabete di tipo 2", "ipertensione", "asma bronchiale", "depressione", "ernia del disco",
             "celiachia", "emicrania cronica", "allergia alla penicillina", "gastrite", "epilessia"]
HEALTH_EN = ["type 2 diabetes", "hypertension", "asthma", "depression", "a slipped disc", "coeliac disease",
             "chronic migraine", "a penicillin allergy", "anxiety disorder", "epilepsy"]
MONTHS_IT = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre",
             "ottobre", "novembre", "dicembre"]
MONTHS_EN = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
             "November", "December"]

# hard negatives
PRODUCTS = ["iPhone 15 Pro", "Windows 11", "Kubernetes", "Visual Studio Code", "PostgreSQL 16", "Claude Code",
            "Google Pixel 8", "Office 365", "Ubuntu 22.04", "Docker Desktop", "Claude", "Redis 7"]
COMPANIES = ["Acme S.r.l.", "Globex Corp", "Rossi & Figli S.p.A.", "Initech Ltd", "Bianchi Logistica S.n.c.",
             "Umbrella Consulting", "Stark Industries", "Nuova Edilizia S.r.l.", "Wayne Enterprises", "Delta Forniture"]
IDENTS = ["get_customer_name", "PersonRepository", "user_email_address", "fiscalCodeValidator", "PhoneNumberField",
          "customer_iban", "ClientAddressService", "parse_birth_date"]
STREETWORDS = ["Via Lattea", "Piazza Pulita", "Corso Principale", "Main Street", "Broadway", "Park Lane",
               "Downing Street", "Via Appia Antica"]


def luhn_digit(num: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(num)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


_ODD = [1, 0, 5, 7, 9, 13, 15, 17, 19, 21, 2, 4, 18, 20, 11, 3, 6, 8, 12, 14, 16, 10, 22, 25, 24, 23]


def fiscal_code(rng: random.Random) -> str:
    L = string.ascii_uppercase
    body = ("".join(rng.choice("BCDFGLMNPRSTVZ") for _ in range(6)) + "%02d" % rng.randint(50, 99)
            + rng.choice("ABCDEHLMPRST") + "%02d" % rng.choice(list(range(1, 29)) + list(range(41, 69)))
            + rng.choice("FHLG") + "%03d" % rng.randint(1, 999))
    total = 0
    for i, ch in enumerate(body):
        idx = int(ch) if ch.isdigit() else L.index(ch)
        total += _ODD[idx] if i % 2 == 0 else idx
    return body + L[total % 26]


def vat_number(rng: random.Random) -> str:
    base = "%07d" % rng.randint(1, 9999999) + "%03d" % rng.randint(1, 120)
    total = 0
    for i, ch in enumerate(base):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return base + str((10 - total % 10) % 10)


def iban(rng: random.Random, spaced: bool) -> str:
    bban = rng.choice(string.ascii_uppercase) + "%05d%05d" % (rng.randint(1000, 99999), rng.randint(1000, 99999)) \
        + "%012d" % rng.randint(1, 10**12 - 1)
    num = "".join(str(int(c, 36)) for c in bban + "IT00")
    check = "%02d" % (98 - int(num) % 97)
    out = "IT" + check + bban
    return " ".join(out[i:i + 4] for i in range(0, len(out), 4)) if spaced else out


def card(rng: random.Random) -> str:
    base = rng.choice(["4", "51", "52", "37"]) 
    n = 15 if base == "37" else 16
    body = base + "".join(rng.choice(string.digits) for _ in range(n - 1 - len(base)))
    full = body + luhn_digit(body)
    if n == 16:
        return rng.choice([" ", "-", ""]).join(full[i:i + 4] for i in range(0, 16, 4))
    return full[:4] + " " + full[4:10] + " " + full[10:]


def phone_it(rng: random.Random) -> str:
    mob = "3%02d" % rng.randint(20, 99)
    land = rng.choice(["02", "06", "011", "051", "055", "081"])
    return rng.choice([
        f"{mob} {rng.randint(100000, 9999999)}", f"+39 {mob} {rng.randint(1000000, 9999999)}",
        f"{mob}.{rng.randint(100, 999)}.{rng.randint(1000, 9999)}", f"+39 {mob} {rng.randint(100, 999)} {rng.randint(1000, 9999)}",
        f"{land} {rng.randint(1000000, 9999999)}", f"{land}-{rng.randint(100000, 999999)}",
        f"{mob}{rng.randint(1000000, 9999999)}", f"0039 {mob} {rng.randint(100, 999)}{rng.randint(1000, 9999)}"])


def phone_en(rng: random.Random) -> str:
    return rng.choice([
        f"+44 7700 90{rng.randint(1000, 9999)}", f"07700 90{rng.randint(1000, 9999)}",
        f"({rng.choice([415, 212, 303])}) 555-01{rng.randint(10, 99)}", f"+1 {rng.choice([415, 617, 206])} 555 01{rng.randint(10, 99)}",
        f"020 7946 0{rng.randint(100, 999)}", f"{rng.choice([415, 212])}-555-01{rng.randint(10, 99)}"])


def rand_alnum(rng: random.Random, n: int, alphabet=string.ascii_letters + string.digits) -> str:
    return "".join(rng.choice(alphabet) for _ in range(n))


def password(rng: random.Random) -> str:
    return rng.choice(["Tr0ub4dor&", "Sup3r!", "Winter", "Qwerty#", "M1rai@"]) + rand_alnum(rng, 4) + rng.choice("!#$%") + str(rng.randint(10, 99))


def api_key(rng: random.Random) -> str:
    return rng.choice([lambda: "sk-live-" + rand_alnum(rng, 24), lambda: "AKIA" + rand_alnum(rng, 16, string.ascii_uppercase + string.digits),
                       lambda: "ghp_" + rand_alnum(rng, 36), lambda: "tok-" + rand_alnum(rng, 12, string.digits) + "-" + rand_alnum(rng, 20)])()


def dob(rng: random.Random, lang: str) -> str:
    d, m, y = rng.randint(1, 28), rng.randint(1, 12), rng.randint(1950, 2002)
    if lang == "it":
        return rng.choice([f"{d:02d}/{m:02d}/{y}", f"{d} {MONTHS_IT[m - 1]} {y}", f"{d:02d}-{m:02d}-{y}"])
    return rng.choice([f"{MONTHS_EN[m - 1]} {d}, {y}", f"{y}-{m:02d}-{d:02d}", f"{d} {MONTHS_EN[m - 1]} {y}", f"{m:02d}/{d:02d}/{y}"])


def make_slots(rng: random.Random, lang: str):
    F, L = (FIRST_IT, LAST_IT) if lang == "it" else (FIRST_EN, LAST_EN)
    person = lambda: rng.choice(F) + " " + rng.choice(L)  # noqa: E731
    def email():
        f, l = rng.choice(F).lower(), rng.choice(L).lower().replace(" ", "")
        return rng.choice([f"{f}.{l}", f"{f[0]}.{l}", f"{f}{l}", f"{l}{rng.randint(1, 99)}"]) + "@" + rng.choice(["example.com", "example.org", "example.net"])
    street = lambda: rng.choice(STREET_IT) + " " + str(rng.randint(1, 120)) if lang == "it" else str(rng.randint(1, 120)) + " " + rng.choice(STREET_EN)  # noqa: E731
    return {
        "PERSON": lambda: ("PERSON", person()),
        "FIRST": lambda: ("PERSON", rng.choice(F)),
        "LAST": lambda: ("PERSON", rng.choice(L)),
        "CITY": lambda: ("LOCATION", rng.choice(CITY_IT if lang == "it" else CITY_EN)),
        "STREET": lambda: ("LOCATION", street()),
        "EMAIL": lambda: ("EMAIL", email()),
        "PHONE": lambda: ("PHONE", phone_it(rng) if lang == "it" else phone_en(rng)),
        "PHONE_IT": lambda: ("PHONE", phone_it(rng)),
        "FISCAL_CODE": lambda: ("FISCAL_CODE", fiscal_code(rng)),
        "VAT": lambda: ("VAT_NUMBER", rng.choice(["", "IT"]) + vat_number(rng)),
        "IBAN": lambda: ("IBAN", iban(rng, rng.random() < 0.4)),
        "CARD": lambda: ("CREDIT_CARD", card(rng)),
        "DOB": lambda: ("DATE_OF_BIRTH", dob(rng, lang)),
        "HEALTH": lambda: ("HEALTH_DATA", rng.choice(HEALTH_IT if lang == "it" else HEALTH_EN)),
        "PASSWORD": lambda: ("SECRET", password(rng)),
        "API_KEY": lambda: ("SECRET", api_key(rng)),
        # negatives: plain text, no gold span
        "N_INVOICE": lambda: (None, rng.choice([f"FT-2024-{rng.randint(1000, 9999):06d}", f"INV-2024-{rng.randint(100, 9999):05d}", f"{rng.randint(1, 900)}/2024", f"2024/{rng.randint(100, 999)}-A"])),
        "N_ORDER": lambda: (None, rng.choice([f"3{rng.randint(10**8, 10**9 - 1)}", f"{rng.randint(10**9, 10**10 - 1)}", f"ORD{rng.randint(10**6, 10**7 - 1)}", f"0{rng.randint(10**8, 10**9 - 1)}"])),
        "N_TICKET": lambda: (None, f"{rng.choice(['SUP', 'PRJ', 'BUG'])}-{rng.randint(100, 9999)}"),
        "N_PRODUCT": lambda: (None, rng.choice(PRODUCTS)),
        "N_COMPANY": lambda: (None, rng.choice(COMPANIES)),
        "N_IDENT": lambda: (None, rng.choice(IDENTS)),
        "N_STREETWORD": lambda: (None, rng.choice(STREETWORDS)),
        "N_VERSION": lambda: (None, f"v{rng.randint(1, 9)}.{rng.randint(0, 20)}.{rng.randint(0, 20)}"),
        "N_IP": lambda: (None, f"192.168.{rng.randint(0, 9)}.{rng.randint(1, 254)}"),
        "N_AMOUNT": lambda: (None, (f"€ {rng.randint(1, 9)}.{rng.randint(100, 999)},00" if lang == "it" else f"${rng.randint(1, 9)},{rng.randint(100, 999)}.00")),
    }


IT = [
    "Buongiorno <<PERSON>>,\nin allegato la fattura <<N_INVOICE>> per l'ordine <<N_ORDER>>. Per qualsiasi dubbio mi trova al <<PHONE_IT>>.\nCordiali saluti,\n<<PERSON>>",
    "nome,cognome,email,telefono\n<<FIRST>>,<<LAST>>,<<EMAIL>>,<<PHONE_IT>>\n<<FIRST>>,<<LAST>>,<<EMAIL>>,<<PHONE_IT>>",
    "Ticket <<N_TICKET>>: il cliente <<PERSON>> (<<EMAIL>>) segnala che il pagamento con carta <<CARD>> è stato rifiutato.",
    "Note riunione del 12/05\nPartecipanti: <<PERSON>>, <<PERSON>>, <<PERSON>>\n- aggiornamento sul progetto <<N_PRODUCT>>\n- prossimo incontro a <<CITY>>",
    "# config produzione\nDB_HOST=db.example.com\nDB_USER=admin\nDB_PASSWORD=<<PASSWORD>>\nAPI_KEY=<<API_KEY>>\n",
    "def get_customer(cf):\n    # TODO: il cliente <<PERSON>> (CF <<FISCAL_CODE>>) ha problemi con il login\n    return db.query(cf)",
    "2024-03-12 10:42:01 INFO user=<<EMAIL>> ip=10.0.0.14 action=login ok\n2024-03-12 10:42:07 WARN ordine <<N_ORDER>> in attesa",
    "Scheda dipendente: <<PERSON>>, nato il <<DOB>>, codice fiscale <<FISCAL_CODE>>, residente in <<STREET>>, <<CITY>>.",
    "Il paziente <<PERSON>> (nato il <<DOB>>) riferisce <<HEALTH>>. Prescritta visita di controllo.",
    "Fattura <<N_INVOICE>> intestata a <<N_COMPANY>>, P.IVA <<VAT>>, IBAN <<IBAN>>, importo <<N_AMOUNT>>.",
    "Gentile <<PERSON>>, le confermo l'appuntamento a <<CITY>> per giovedì. Può chiamarmi al <<PHONE_IT>> o scrivere a <<EMAIL>>.",
    "Bonifico a favore di <<PERSON>>, IBAN <<IBAN>>, causale: fattura <<N_INVOICE>>.",
    "Ordine <<N_ORDER>> spedito a <<PERSON>>, <<STREET>>, <<CITY>>. Tel. corriere <<PHONE_IT>>.",
    "Ho aggiornato <<N_PRODUCT>> alla versione <<N_VERSION>> e riavviato il servizio. Claude Code mi ha suggerito di cambiare la funzione <<N_IDENT>>.",
    "L'ordine <<N_ORDER>> della <<N_COMPANY>> è in ritardo, ticket <<N_TICKET>> aperto. Importo <<N_AMOUNT>>.",
    "Il magazzino è in <<N_STREETWORD>> vicino al nuovo reparto; il server risponde su <<N_IP>>.",
    "customers = [\n    {\"name\": \"<<PERSON>>\", \"email\": \"<<EMAIL>>\"},\n    {\"name\": \"<<PERSON>>\", \"email\": \"<<EMAIL>>\"},\n]",
    "ciao, puoi sentire <<PERSON>>? il numero è <<PHONE_IT>>, lavora a <<CITY>>",
    "SELECT * FROM clienti WHERE codice_fiscale = '<<FISCAL_CODE>>' OR partita_iva = '<<VAT>>';",
    "Il cliente <<PERSON>> ha pagato con la carta <<CARD>> scadenza 08/27.",
    "Colloquio con <<PERSON>>: candidata di <<CITY>>, nata il <<DOB>>. Ha segnalato <<HEALTH>> e chiede flessibilità oraria.",
    "Reset password per <<EMAIL>>: nuova password temporanea <<PASSWORD>>, da cambiare al primo accesso.",
    "stripe:\n  secret_key: <<API_KEY>>\n  webhook: https://example.com/hook\nowner: <<EMAIL>>",
    "Rubrica: <<PERSON>> - <<PHONE_IT>>; <<PERSON>> - <<PHONE_IT>>; fornitore <<N_COMPANY>>, rif. <<N_TICKET>>",
    "Verbale: la dottoressa <<PERSON>> ha diagnosticato <<HEALTH>> al sig. <<PERSON>>.",
    "Spedire a: <<PERSON>>\n<<STREET>>\n<<CITY>>\nTel <<PHONE_IT>>",
    "class PersonRepository:\n    def find_by_fiscal_code(self, code):\n        return self.session.get(<<N_IDENT>>, code)  # versione <<N_VERSION>>",
    "Partita IVA <<VAT>> della ditta <<N_COMPANY>>, referente <<PERSON>> (<<PHONE_IT>>).",
    "Mi ha scritto <<PERSON>> da <<EMAIL>>: dice che la sua ricetta per <<HEALTH>> è scaduta.",
    "variable \"admin_password\" {\n  default = \"<<PASSWORD>>\"\n}\n# contatto: <<PERSON>>",
    "Appunti: chiamare <<PERSON>> domani per il preventivo da <<N_AMOUNT>>. Numero: <<PHONE_IT>>.",
    "Il budget Q3 per il progetto <<N_PRODUCT>> è <<N_AMOUNT>>; segue riunione a <<CITY>>.",
    "Anagrafica cliente\nCognome: <<LAST>>\nNome: <<FIRST>>\nCF: <<FISCAL_CODE>>\nData di nascita: <<DOB>>\nTelefono fisso: <<PHONE_IT>>",
]

EN = [
    "Hi <<PERSON>>,\nplease find attached invoice <<N_INVOICE>> for order <<N_ORDER>>. If you have questions call me on <<PHONE>>.\nBest regards,\n<<PERSON>>",
    "first_name,last_name,email,phone\n<<FIRST>>,<<LAST>>,<<EMAIL>>,<<PHONE>>\n<<FIRST>>,<<LAST>>,<<EMAIL>>,<<PHONE>>",
    "Ticket <<N_TICKET>>: customer <<PERSON>> (<<EMAIL>>) reports that the payment with card <<CARD>> was declined.",
    "Meeting notes 12 May\nAttendees: <<PERSON>>, <<PERSON>>, <<PERSON>>\n- status update on <<N_PRODUCT>>\n- next meeting in <<CITY>>",
    "# production config\nDB_HOST=db.example.com\nDB_USER=admin\nDB_PASSWORD=<<PASSWORD>>\nAPI_KEY=<<API_KEY>>\n",
    "def get_customer(email):\n    # TODO: customer <<PERSON>> (<<EMAIL>>) cannot log in since the last release\n    return db.query(email)",
    "2024-03-12 10:42:01 INFO user=<<EMAIL>> ip=10.0.0.14 action=login ok\n2024-03-12 10:42:07 WARN order <<N_ORDER>> pending",
    "Employee record: <<PERSON>>, born <<DOB>>, living at <<STREET>>, <<CITY>>.",
    "Patient <<PERSON>> (DOB <<DOB>>) reports <<HEALTH>>. A follow-up visit has been scheduled.",
    "Invoice <<N_INVOICE>> issued to <<N_COMPANY>>, IBAN <<IBAN>>, total <<N_AMOUNT>>.",
    "Dear <<PERSON>>, I confirm our appointment in <<CITY>> on Thursday. You can reach me on <<PHONE>> or at <<EMAIL>>.",
    "Wire transfer to <<PERSON>>, IBAN <<IBAN>>, reference: invoice <<N_INVOICE>>.",
    "Order <<N_ORDER>> shipped to <<PERSON>>, <<STREET>>, <<CITY>>. Courier phone <<PHONE>>.",
    "I upgraded <<N_PRODUCT>> to <<N_VERSION>> and restarted the service. Claude Code suggested renaming the function <<N_IDENT>>.",
    "Order <<N_ORDER>> from <<N_COMPANY>> is delayed, ticket <<N_TICKET>> opened. Amount <<N_AMOUNT>>.",
    "The warehouse is next to <<N_STREETWORD>> near the new department; the server answers on <<N_IP>>.",
    "customers = [\n    {\"name\": \"<<PERSON>>\", \"email\": \"<<EMAIL>>\"},\n    {\"name\": \"<<PERSON>>\", \"email\": \"<<EMAIL>>\"},\n]",
    "hey, can you talk to <<PERSON>>? the number is <<PHONE>>, based in <<CITY>>",
    "SELECT * FROM customers WHERE email = '<<EMAIL>>' OR vat_id = '<<VAT>>';",
    "Customer <<PERSON>> paid with card <<CARD>> expiring 08/27.",
    "Interview with <<PERSON>>: candidate from <<CITY>>, born <<DOB>>. Mentioned <<HEALTH>> and asked for flexible hours.",
    "Password reset for <<EMAIL>>: temporary password <<PASSWORD>>, to be changed at first login.",
    "stripe:\n  secret_key: <<API_KEY>>\n  webhook: https://example.com/hook\nowner: <<EMAIL>>",
    "Address book: <<PERSON>> - <<PHONE>>; <<PERSON>> - <<PHONE>>; supplier <<N_COMPANY>>, ref. <<N_TICKET>>",
    "Notes: Dr. <<PERSON>> diagnosed <<HEALTH>> in Mr. <<PERSON>>.",
    "Ship to: <<PERSON>>\n<<STREET>>\n<<CITY>>\nPhone <<PHONE>>",
    "class PersonRepository:\n    def find_by_email(self, email):\n        return self.session.get(<<N_IDENT>>, email)  # version <<N_VERSION>>",
    "Company <<N_COMPANY>>, VAT <<VAT>>, contact <<PERSON>> (<<PHONE>>).",
    "<<PERSON>> wrote from <<EMAIL>>: says the prescription for <<HEALTH>> has expired.",
    "variable \"admin_password\" {\n  default = \"<<PASSWORD>>\"\n}\n# contact: <<PERSON>>",
    "Reminder: call <<PERSON>> tomorrow about the quote of <<N_AMOUNT>>. Number: <<PHONE>>.",
    "The Q3 budget for project <<N_PRODUCT>> is <<N_AMOUNT>>; followed by a meeting in <<CITY>>.",
    "Customer record\nSurname: <<LAST>>\nFirst name: <<FIRST>>\nDate of birth: <<DOB>>\nLandline: <<PHONE>>\nNote: tax code <<FISCAL_CODE>>",
]

# Hand-written texts: [[TYPE:value]] marks a gold span.
MANUAL_IT = [
    "ok ho sentito [[PERSON:mario rossi]] ieri, dice che ripassa lunedì",
    "Il dott. [[PERSON:Paolo Ferretti]] ha prescritto riposo per [[HEALTH_DATA:lombosciatalgia]].",
    "mail da [[EMAIL:g.verdi@example.com]]: \"non riesco ad accedere al portale\"",
    "Chiamare [[PERSON:Giovanni]] (cell. [[PHONE:333 4567890]]) per la consegna a [[LOCATION:Pavia]].",
    "Le linee guida del progetto Claude Code vanno nel file CLAUDE.md, non nel README.",
    "Pratica n. 3405671234 aperta il 04/02. Protocollo 2024/00812. Nessun dato personale.",
    "if user.nome == 'admin': password = '[[SECRET:Adm1n!Nimbo#2024]]'  # TODO togliere",
    "[[PERSON:Beatrice De Santis]], nata a [[LOCATION:Cagliari]] il [[DATE_OF_BIRTH:03/11/1991]], assunta come impiegata.",
    "Esempio di IBAN per i test: [[IBAN:IT60X0542811101000000123456]], intestato a [[PERSON:Anna Neri]].",
    "Il Ristorante Da Mario in via Roma ha 40 coperti; il cliente [[PERSON:Luigi Fabbri]] ha prenotato.",
    "Scrivi a [[PERSON:Sofia]] che la riunione di Marzo slitta. Il progetto Ferrari Cloud resta invariato.",
    "token github: [[SECRET:ghp_Zk3Q9xT1aB7cD2eF5gH8jK4mN6pR0sU2vW9y]] (scade a fine mese)",
    "Mutuo intestato a [[PERSON:Roberto Gallo]], CF [[FISCAL_CODE:GLLRRT80A01F205N]], rata da € 640,00 al mese.",
    "Dati: [[LOCATION:Via Lattea 14]], [[LOCATION:Torino]]; telefono ufficio [[PHONE:011 5551234]]; matricola 3481122907.",
    "SELECT nome FROM pazienti WHERE diagnosi = '[[HEALTH_DATA:sclerosi multipla]]' LIMIT 10;",
    "La Dott.ssa [[PERSON:Elisa Monti]] riceve a [[LOCATION:Bologna]] il martedì, tel. [[PHONE:051 6140000]].",
]
MANUAL_EN = [
    "ok so i spoke to [[PERSON:john smith]] yesterday, he will call back on monday",
    "Dr. [[PERSON:Helen Marshall]] prescribed rest for [[HEALTH_DATA:lower back pain]].",
    "email from [[EMAIL:j.doe@example.com]]: \"I can't log in to the portal\"",
    "Call [[PERSON:Peter]] (mobile [[PHONE:+44 7700 900123]]) about the delivery to [[LOCATION:Leeds]].",
    "The project guidelines for Claude Code go in CLAUDE.md, not in the README.",
    "Case no. 3405671234 opened on 4 Feb. Reference 2024/00812. No personal data here.",
    "if user.name == 'admin': password = '[[SECRET:Adm1n!Nimbo#2024]]'  # TODO remove",
    "[[PERSON:Grace Holloway]], born in [[LOCATION:Glasgow]] on [[DATE_OF_BIRTH:3 November 1991]], was hired as an analyst.",
    "Example IBAN for tests: [[IBAN:GB82WEST12345698765432]], for the account of [[PERSON:Anna Black]].",
    "The Red Lion pub on High Street seats 40; customer [[PERSON:Luke Fisher]] booked a table.",
    "Tell [[PERSON:Sophie]] the March meeting is moving. The Jordan Valley project stays as is.",
    "github token: [[SECRET:ghp_Zk3Q9xT1aB7cD2eF5gH8jK4mN6pR0sU2vW9y]] (expires end of month)",
    "Mortgage in the name of [[PERSON:Robert Gallagher]], rate of $640.00 per month.",
    "Data: [[LOCATION:Park Lane 14]], ext. 3481122907 is the asset tag; office line [[PHONE:(415) 555-0132]].",
    "SELECT name FROM patients WHERE diagnosis = '[[HEALTH_DATA:multiple sclerosis]]' LIMIT 10;",
    "Dr. [[PERSON:Emma Watson-Clarke]] sees patients in [[LOCATION:Bristol]] on Tuesdays, phone [[PHONE:0117 496 0123]].",
]

SLOT_RE = re.compile(r"<<(\w+?)(?:#(\d+))?>>")
MARK_RE = re.compile(r"\[\[([A-Z_]+):(.*?)\]\]", re.S)


def render_template(tpl: str, rng: random.Random, lang: str):
    slots = make_slots(rng, lang)
    memo: dict[tuple[str, str], tuple] = {}

    def sub(m):
        name, tag = m.group(1), m.group(2)
        if tag is not None and (name, tag) in memo:
            type_, value = memo[(name, tag)]
        else:
            type_, value = slots[name]()
            if tag is not None:
                memo[(name, tag)] = (type_, value)
        return f"[[{type_}:{value}]]" if type_ else value

    return parse_markup(SLOT_RE.sub(sub, tpl))


def parse_markup(marked: str):
    text, spans, pos = [], [], 0
    out_len = 0
    for m in MARK_RE.finditer(marked):
        chunk = marked[pos:m.start()]
        text.append(chunk)
        out_len += len(chunk)
        value = m.group(2)
        spans.append({"start": out_len, "end": out_len + len(value), "type": m.group(1)})
        text.append(value)
        out_len += len(value)
        pos = m.end()
    text.append(marked[pos:])
    full = "".join(text)
    for s in spans:
        assert full[s["start"]:s["end"]].strip() == full[s["start"]:s["end"]], (full, s)
    return full, spans


def build():
    rows = []
    for lang, templates, manual in (("it", IT, MANUAL_IT), ("en", EN, MANUAL_EN)):
        for i, tpl in enumerate(templates):
            for rep in range(2):
                rng = random.Random(f"pii-bench-{lang}-{i}-{rep}")
                text, spans = render_template(tpl, rng, lang)
                rows.append({"id": f"{lang}-t{i:02d}-{rep}", "lang": lang, "source": "template", "text": text, "spans": spans})
        for j, marked in enumerate(manual):
            text, spans = parse_markup(marked)
            rows.append({"id": f"{lang}-m{j:02d}", "lang": lang, "source": "manual", "text": text, "spans": spans})
    return rows


if __name__ == "__main__":
    rows = build()
    with OUT.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"wrote {len(rows)} texts to {OUT}")
