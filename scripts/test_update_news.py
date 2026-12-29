"""Tests sans réseau : python -m unittest discover -s scripts"""
import json
import re
import unittest
from datetime import datetime, timezone
from unittest import mock

import update_news as news

NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
FEED = {"source": "Test", "url": "", "categorie": "Vidéos", "langue": "fr"}


def rss(*items: str) -> bytes:
    return f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>T</title>{"".join(items)}</channel></rss>'.encode()


def item(title="Titre", link="https://ex.com/a", date="Mon, 28 Dec 2026 10:00:00 +0000", summary="Texte"):
    return f"<item><title><![CDATA[{title}]]></title><link>{link}</link><pubDate>{date}</pubDate><description><![CDATA[{summary}]]></description></item>"


class UpdateNews(unittest.TestCase):
    def read(self, *items, **feed):
        return news.read_feed(rss(*items), {**FEED, **feed}, NOW)

    def test_article_nettoye(self):
        [a] = self.read(item("L&#39;été <b>eFootball</b>", "http://EX.com/a?utm_source=x&id=2#b", summary='<p>Bonjour</p><script>x</script> https://t.co/a #tag ' + "mot " * 100))
        self.assertEqual(a["titre"], "L'été eFootball")
        self.assertEqual(a["lien"], "https://ex.com/a?id=2")
        self.assertEqual(a["date"], "2026-12-28T10:00:00Z")
        self.assertLessEqual(len(a["resume"]), news.SUMMARY_LENGTH + 1)
        self.assertNotRegex(a["resume"], r"[<>#]|https?:")

    def test_titre_repete_dans_le_resume(self):
        self.assertEqual(self.read(item("Mon titre", summary="Site.net Mon titre La suite"), categorie="Jeux de foot")[0]["resume"], "La suite")
        self.assertEqual(self.read(item(summary="Début [&#8230;] L'article Titre est apparu en premier"), categorie="Jeux de foot")[0]["resume"], "Début…")

    def test_dix_derniers_du_plus_recent_au_plus_ancien(self):
        articles = self.read(*[item(f"Titre {d}", f"https://ex.com/{d}", f"{d:02} Dec 2026 10:00:00 +0000") for d in range(1, 16)])
        self.assertEqual([a["titre"] for a in articles], [f"Titre {d}" for d in range(15, 5, -1)])

    def test_liens_dangereux_ignores(self):
        self.assertEqual(self.read(item(link="javascript:alert(1)"), item(link="/relatif")), [])

    def test_filtre_et_categorie(self):
        titles = [a["titre"] for a in self.read(item("GTA 6"), item("EA Sports FC 27", "https://ex.com/b"), filtre=news.FOOTBALL)]
        self.assertEqual(titles, ["EA Sports FC 27"])
        self.assertEqual(self.read(item("MOBILE FINAL: A vs B"))[0]["categorie"], "Esport")

    def test_date_absente_ou_future(self):
        for date in ("", "Fri, 01 Jan 2100 10:00:00 +0000"):
            self.assertEqual(self.read(item(date=date))[0]["date"], "2026-12-29T12:00:00Z")

    def test_flux_illisible(self):
        with self.assertRaises(ValueError):
            news.read_feed(b"<html>maintenance</html>", FEED, NOW)

    def test_doublons(self):
        a, b, c = self.read(item("Été : FC", "https://ex.com/1"), item("ete fc", "https://ex.com/2"), item("Autre", "https://ex.com/1?utm_medium=rss"))
        self.assertEqual(news.merge([a], [b, c]), [a])
        self.assertEqual(len(news.merge([], [{**a, "titre": "日本", "lien": "x"}, {**a, "titre": "東京", "lien": "y"}])), 2)

    def test_plafond(self):
        [a] = self.read(item())
        many = [{**a, "titre": f"T{i}", "lien": f"l{i}", "date": f"2026-01-01T00:{i // 60:02}:{i % 60:02}Z"} for i in range(80)]
        kept = news.merge(many, [])
        self.assertEqual((len(kept), kept[0]["titre"]), (news.MAX_ARTICLES, "T79"))
        self.assertEqual(news.merge(kept, []), kept)

    def test_texte_et_image(self):
        body = '<p><img src="https://ex.com/i.png"></p><p>Une phrase complète pour commencer.</p><p>Period</p><p>03/12/2026 - 17/12/2026</p><p>For all the latest news</p><p>Site</p>'
        [a] = self.read(item(summary=body))
        self.assertEqual(a["texte"], ["Une phrase complète pour commencer.", "Period : 03/12/2026 - 17/12/2026"])
        self.assertEqual(a["image"], "https://ex.com/i.png")
        self.assertEqual(self.read(item(link="https://www.youtube.com/shorts/vOYkW2Tnd1I"))[0]["image"], "https://i.ytimg.com/vi/vOYkW2Tnd1I/hqdefault.jpg")
        self.assertIsNone(self.read(item(summary='<img src="javascript:x">'))[0]["image"])
        long = self.read(item(summary="".join(f"<p>{'mot ' * 60}.</p>" for _ in range(9))))[0]["texte"]
        self.assertLessEqual(sum(map(len, long)), news.TEXT_LENGTH)

    def test_presentation_de_la_page(self):
        page = """<meta name="viewport" content="x"><meta property="og:description" content="L&#039;article complet, avec plus de détails." />""".encode()
        articles = self.read(item(summary="Court [&#8230;]"), categorie="Jeux de foot")
        self.assertEqual(news.complete(articles, set(), lambda url: page)[0]["texte"], ["L'article complet, avec plus de détails."])
        self.assertEqual(news.complete(articles, {articles[0]["lien"]}, lambda url: page), articles)
        self.assertEqual(news.complete(articles, set(), lambda url: b"<html>"), articles)

    def test_long_texte_traduit_par_morceaux(self):
        sent = []
        text = " ".join(f"Phrase numéro {i} avec quelques mots." for i in range(40))
        self.assertEqual(news.translate_long(text, "en", lambda t, s: sent.append(t) or t), text)
        self.assertGreater(len(sent), 1)
        self.assertTrue(all(len(t.encode()) <= news.TRANSLATION_BYTES for t in sent))

    def test_traduction(self):
        english, french = self.read(item("Epic: Alex"), item("Déjà", "https://ex.com/b"))
        english = {**english, "langue": "en"}
        a, b = news.to_french([english, french], lambda text, source: f"{source}:{text}")
        self.assertEqual((a["titre"], a["resume"], a["langue"], a["titre_original"]), ("en:Epic: Alex", "en:Texte", "fr", "Epic: Alex"))
        self.assertEqual(b, french)
        # Relu dans le flux, un article déjà traduit n'est ni ajouté ni remplacé
        self.assertEqual(news.merge([a], [english, {**english, "lien": "https://ex.com/c"}]), [a])

    def test_traduction_en_panne(self):
        calls = []

        def broken(text, source):
            calls.append(text)
            raise ValueError("panne")

        articles = [{**a, "langue": "en"} for a in self.read(item(), item("B", "https://ex.com/b"))]
        self.assertEqual(news.to_french(articles, broken), articles)
        self.assertEqual(len(calls), 1)

    def test_reponse_du_traducteur(self):
        def answer(text, status=200, **more):
            return json.dumps({"responseStatus": status, "responseData": {"translatedText": text}, **more}).encode()

        with mock.patch.object(news, "download", return_value=answer("Épopée : Alex")):
            self.assertEqual(news.translate("Epic: Alex", "en"), "Épique : Alex")
        with mock.patch.object(news, "download", return_value=answer("UN OBJECTIF")):
            self.assertEqual(news.translate("A GOAL", "en"), "UN BUT")
        for bad in (answer(None), answer("x", 429), answer("x", quotaFinished=True), answer("MYMEMORY WARNING: LIMIT")):
            with mock.patch.object(news, "download", return_value=bad), self.assertRaises(ValueError):
                news.translate("Hello", "en")

    def test_aucune_adresse_de_flux_en_double(self):
        urls = [f["url"] for f in news.FEEDS]
        self.assertEqual(len(urls), len(set(urls)))
        self.assertTrue(all(re.match(r"https://", u) for u in urls))


if __name__ == "__main__":
    unittest.main()
