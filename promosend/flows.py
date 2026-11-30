"""Fluxos independentes por provedor: busca, geração de links e limpeza."""
import logging
import random
import re
import threading
import time
import traceback
from html import escape

from . import db, supabase, telegram, whatsapp
from .providers import PROVIDERS

log = logging.getLogger(__name__)

POST_JOB = "whatsapp.postagem"
POPULAR_JOB = "popular.grupo"  # prefixo: cada bot tem o seu job popular.grupo.<id>
FLOW_LABELS = {"busca": "Busca de produtos", "links": "Gerar links de afiliado", "limpeza": "Limpar produtos",
               "postagem": "Postar produtos nos grupos e canais", "grupo": "Adicionar números ao grupo"}


def _error(job, message):
    """Registra o erro com o traceback; chame dentro de um except."""
    log.exception("%s: %s", job, message)
    db.log(job, "erro", message, traceback.format_exc())


def config(pkey):
    return db.provider_config(pkey, PROVIDERS[pkey].FIELDS)


def busca(pkey):
    prov, cfg = PROVIDERS[pkey], config(pkey)
    terms = [dict(t) for t in db.rows("SELECT term, grupo, max_items FROM terms WHERE provider = ? AND active = 1", pkey)
             if not hasattr(prov, "accepts") or prov.accepts(t["term"], cfg)]
    terms += prov.fixed_terms(cfg) if hasattr(prov, "fixed_terms") else []
    if not terms:
        return "nenhum termo ativo para a configuração atual"
    job, total, failed = f"{pkey}.busca", 0, 0
    for i, t in enumerate(terms):
        if i:
            time.sleep(prov.SEARCH_DELAY)
        try:
            items = prov.search(t["term"], cfg)
        except Exception as e:
            _error(job, f"Termo {t['term']!r}: {e}")
            failed += 1
            continue
        if t.get("max_items"):
            items = items[:t["max_items"]]
        db.upsert_products(pkey, t["grupo"], items)
        if items:
            db.log(job, "info", f"Termo {t['term']!r}: {len(items)} produtos")
        else:
            db.log(job, "aviso", f"Termo {t['term']!r}: nenhum produto encontrado (confira a URL ou os filtros; "
                                 "o layout da página pode ter mudado)")
        total += len(items)
    return f"{total} produtos de {len(terms)} termos" + (f", {failed} com erro" if failed else "")


def links(pkey):
    prov, cfg = PROVIDERS[pkey], config(pkey)
    pending = [r["url"] for r in db.rows(
        "SELECT url FROM products WHERE provider = ? AND COALESCE(affiliate_url, '') = '' AND url IS NOT NULL", pkey)]
    job, done, failed = f"{pkey}.links", 0, []
    for original, short, error in prov.generate_links(pending, cfg):
        if short:  # grava na hora: se o fluxo cair no meio, o que já saiu fica salvo
            # bloqueado ganha o link mas continua bloqueado até alguém liberar
            done += db.execute("UPDATE products SET affiliate_url = ?, "
                               "status = CASE status WHEN 'BLOQUEADO' THEN status ELSE 'PRONTO' END "
                               "WHERE provider = ? AND url = ?", short, pkey, original)
        else:
            failed.append(f"{original}: {error}")
    if failed:
        db.log(job, "aviso", f"{len(failed)} de {len(pending)} produtos ficaram sem link", "\n".join(failed))
    return f"{done} de {len(pending)} links gerados"


def limpeza(pkey):
    return f"{db.execute('DELETE FROM products WHERE provider = ?', pkey)} produtos removidos"


def brl(v):
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


STORES = {"mercadolivre": "NO MERCADO LIVRE", "ml_api": "NO MERCADO LIVRE", "amazon": "NA AMAZON", "shopee": "NA SHOPEE"}
GROUP_INVITE = "https://chat.whatsapp.com/KTtJOiS5GPS819NrfySgtz"


def caption(p, html=False):
    """Texto do post: marcação do WhatsApp ou HTML do Telegram."""
    b, s, e = ("<b>{}</b>", "<s>{}</s>", escape) if html else ("*{}*", "~{}~", str)
    store = STORES.get(p["provider"], "NA " + p["provider"].upper())
    lines = [b.format(f"🏷️ DESCONTÃO {store} 🏷️"), "", f"📦 {e(p['name'])}", ""]
    old, price = p["price_original"], p["price"]
    if old and old > price:
        lines.append(s.format(brl(old)))
    lines.append(b.format(f"💥 {brl(price)}") + (f"   {e(p['discount'])}" if p["discount"] else ""))
    if old and old > price:
        lines.append(f"🤑 Você economiza {brl(old - price)}")
    lines += ["", b.format(f"👉 VER {store}:"), f"🛒 {e(p['affiliate_url'])}", "",
              "⏰ Oferta por tempo limitado — pode acabar a qualquer momento.", "",
              f"🔗 Convide um amigo para o grupo: {GROUP_INVITE}"]
    return "\n".join(lines)


def postagem(_=None, sleep=time.sleep):
    url, tg_token = db.get_setting("whatsapp.url"), db.get_setting("telegram.token")
    count = int(db.get_setting("whatsapp.post_count", "1") or 1)
    adders = popular_bot_ids()  # bot do Popular Grupo nunca posta produto
    targets = [("whatsapp", t["token"], t["jid"], f"{t['name']} (bot {t['bot']})") for t in db.rows(
        "SELECT b.id, b.token, b.name AS bot, g.jid, g.name FROM bots b JOIN bot_groups g ON g.bot_id = b.id "
        "WHERE b.posts = 1") if t["id"] not in adders] if url else []
    if tg_token:
        targets += [("telegram", tg_token, chat, f"{chat} (Telegram)")
                    for chat in db.get_setting("telegram.chats").split()]
    if not targets:
        return "configure um bot do WhatsApp com grupos ou um chat do Telegram"
    products = db.rows("SELECT * FROM products WHERE status = 'PRONTO' AND COALESCE(affiliate_url, '') != '' "
                       "ORDER BY RANDOM() LIMIT ?", count)
    sent, errors, first = 0, 0, True
    for p in products:
        ok = False
        for kind, token, chat, label in targets:
            if not first:
                sleep(random.uniform(1, 5))
            first = False
            try:
                if kind == "telegram":
                    telegram.send_photo(token, chat, p["image"], caption(p, html=True))
                else:
                    whatsapp.send_text(url, token, chat, caption(p))
                ok, sent = True, sent + 1
                db.log(POST_JOB, "info", f"Postado {p['name']!r} em {label}")
            except Exception as e:
                _error(POST_JOB, f"{p['name']!r} em {label}: {e}")
                errors += 1
        if ok:
            db.execute("UPDATE products SET status = 'ENVIADO' WHERE id = ?", p["id"])
    if not products:
        return "nenhum produto PRONTO para postar"
    return f"{len(products)} produtos, {sent} postagens" + (f", {errors} com erro" if errors else "")


def popular_bot_ids():
    return {int(i) for i in db.get_setting("popular.bots").split()}


def popular_job(bid):
    return f"{POPULAR_JOB}.{bid}"


_popular_lock = threading.Lock()


def popular_grupo(bid, sleep=time.sleep):
    """Pega números pendentes no Supabase e adiciona no grupo do bot, com a quantidade configurada para ele."""
    job, cfg = popular_job(bid), f"popular.{bid}."
    url, group = db.get_setting("whatsapp.url"), db.get_setting(cfg + "group")
    sb = (db.get_setting("popular.supabase_url"), db.get_setting("popular.supabase_key"),
          db.get_setting("popular.table", "numeros"))
    bot = db.row("SELECT id, name, token FROM bots WHERE id = ?", bid)
    if not (url and group and bot and bid in popular_bot_ids()):
        return "configure o wuzapi, o bot e o grupo"
    with _popular_lock:  # dois bots ao mesmo tempo pegariam os mesmos números pendentes
        numbers = supabase.pending(*sb, int(db.get_setting(cfg + "count", "10") or 10))
        if not numbers:
            return "nenhum número pendente no Supabase"
        added = 0
        for i, numero in enumerate(numbers):
            if i:
                sleep(random.uniform(1, 4))
            try:
                whatsapp.add_participant(url, bot["token"], group, re.sub(r"\D", "", str(numero)))
                status, added = "ADICIONADO", added + 1
                db.log(job, "info", f"{numero} adicionado pelo bot {bot['name']}")
            except Exception as e:
                status = "ERRO"  # não volta para a fila: evita insistir num número que o WhatsApp recusou
                _error(job, f"{numero} pelo bot {bot['name']}: {e}")
            try:
                supabase.set_status(*sb, numero, status)
            except Exception as e:
                _error(job, f"{numero}: não consegui gravar o status {status} no Supabase: {e}")
    failed = len(numbers) - added
    return f"{added} de {len(numbers)} números adicionados" + (f", {failed} com erro" if failed else "")


FLOWS = {"busca": busca, "links": links, "limpeza": limpeza}


def default_jobs():
    jobs = {f"{p}.{f}": cron for p, prov in PROVIDERS.items() for f, cron in prov.DEFAULT_CRONS.items()}
    jobs[POST_JOB] = "*/10 10-22 * * *"
    return jobs


def job_label(job_id):
    pkey, _, flow = job_id.partition(".")
    flow, _, bid = flow.partition(".")
    if pkey == "popular" and bid:
        b = db.row("SELECT name FROM bots WHERE id = ?", bid)
        return f"Popular Grupo · {b['name'] if b else 'bot ' + bid}"
    name = PROVIDERS[pkey].NAME if pkey in PROVIDERS else {"whatsapp": "WhatsApp e Telegram", "popular": "Popular Grupo",
                                                                     "sistema": "Sistema"}.get(pkey, pkey)
    return f"{name} · {FLOW_LABELS[flow]}" if flow in FLOW_LABELS else name


def run(job_id):
    if job_id == POST_JOB:
        return postagem()
    if job_id.startswith(POPULAR_JOB + "."):
        return popular_grupo(int(job_id.rsplit(".", 1)[1]))
    pkey, flow = job_id.split(".")
    return FLOWS[flow](pkey)
