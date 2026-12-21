"""Tests for generate_manga_yaml.py extraction, normalization, and CLI smoke.

Run with the generator's dependencies available, e.g. in CI:

    uv run --with "pyyaml>=6.0.5,<7" --with "tree-sitter>=0.27,<0.28" \
        --with "tree-sitter-kotlin>=1.1,<2" \
        python -m unittest discover -s tests -v

The CLI smoke test additionally needs a mihomo binary via MIHOMO_BIN.
"""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "generate_manga_yaml", REPO_ROOT / "generate_manga_yaml.py"
)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)


def collect(files: dict[str, str]) -> set[str]:
    sources = [(Path(name), src.encode()) for name, src in files.items()]
    return set(gen.collect_domain_suffixes(sources))


class ExtractorTests(unittest.TestCase):
    def assertHosts(self, files, expect_in=(), expect_out=()):
        got = collect(files)
        for host in expect_in:
            self.assertIn(host, got)
        for host in expect_out:
            self.assertNotIn(host, got)

    def test_configkey_comment_parens(self):
        self.assertHosts(
            {"a.kt": '''
class A(ctx: C) {
    override val configKeyDomain = ConfigKey.Domain("real.com" /* ) ( */)
}
'''},
            expect_in=["real.com"],
        )

    def test_configkey_fully_qualified(self):
        self.assertHosts(
            {"a.kt": '''
class A(ctx: C) {
    override val configKeyDomain = org.koitharu.kotatsu.parsers.config.ConfigKey.Domain("fq.com")
}
'''},
            expect_in=["fq.com"],
        )

    def test_configkey_spread_collection(self):
        self.assertHosts(
            {"a.kt": '''
class A(ctx: C) {
    override val configKeyDomain = ConfigKey.Domain(*domains)
    companion object { val domains = arrayOf("s1.com", "s2.com") }
}
'''},
            expect_in=["s1.com", "s2.com"],
        )

    def test_configkey_if_branches(self):
        self.assertHosts(
            {"a.kt": '''
private const val DOM_A = "auth.com"
private const val DOM_B = "anon.com"
class A(ctx: C) {
    override val configKeyDomain: ConfigKey.Domain
        get() = ConfigKey.Domain(if (ok) DOM_A else DOM_B)
}
'''},
            expect_in=["auth.com", "anon.com"],
        )

    def test_template_delegation_alternates(self):
        self.assertHosts(
            {"a.kt": '''
internal class B(context: Ctx) :
    MadaraParser(context, MangaParserSource.B_PRO, "real.com", "alt.com", 20)
'''},
            expect_in=["real.com", "alt.com"],
        )

    def test_named_domain_and_collections(self):
        self.assertHosts(
            {"a.kt": '''
class C(ctx: Ctx) {
    fun f() {
        val a = SomeBase(domain = "named.com", siteDomains = arrayOf("s1.com", "s2.com"))
        val b = Other(domains = listOf("l1.com"))
        val c = Third(domainArray = setOf("sa.com"), domainList = arrayOf("sl.com"))
    }
}
'''},
            expect_in=["named.com", "s1.com", "s2.com", "l1.com", "sa.com", "sl.com"],
        )

    def test_otherdomain(self):
        self.assertHosts(
            {"a.kt": '''
class D(ctx: Ctx) {
    override val otherDomain = "chap.d.com"
}
'''},
            expect_in=["chap.d.com"],
        )

    def test_functional_and_templates(self):
        self.assertHosts(
            {"a.kt": '''
class E(ctx: Ctx) {
    private val apiUrl = "https://api.e.com/v1"
    val templated = "https://$domain/path"
    val raw = """fetch("https://inner.e.com/x")"""
}
'''},
            expect_in=["api.e.com", "inner.e.com"],
            expect_out=["domain"],
        )

    def test_replace_new_side(self):
        self.assertHosts(
            {"a.kt": '''
fun g(url: String, oldVar: String, newVar: String): String {
    val a = url.replace("old.com", "new.com")
    val b = url.replace(oldVar, "new2.com")
    val c = url.replace("old.com", newVar)
    return a
}
const val NEW_C = "new3.com"
'''},
            expect_in=["new.com", "new2.com"],
            expect_out=["old.com"],
        )

    def test_selector_not_captured(self):
        self.assertHosts(
            {"a.kt": '''
class F(ctx: Ctx) {
    fun f(div: E) {
        val img = div.selectFirst("div.img")
        val isCdn = host.endsWith("cdn-zlib.sk")
    }
}
'''},
            expect_out=["div.img", "cdn-zlib.sk"],
        )

    def test_scoped_constant_collision(self):
        self.assertHosts(
            {
                "a.kt": 'val SHARED_HOST = "aaa-first.com"\nclass A(ctx: C) { val z = 1 }',
                "b.kt": 'val SHARED_HOST = "bbb-local.com"\nclass B(ctx: C) { override val configKeyDomain = ConfigKey.Domain(SHARED_HOST) }',
            },
            expect_in=["bbb-local.com"],
            expect_out=["aaa-first.com"],
        )

    def test_char_literal_and_raw_string(self):
        self.assertHosts(
            {"a.kt": '''
class G(ctx: Ctx) {
    override val configKeyDomain = ConfigKey.Domain("g.com", ')')
    val js = """var s = ")(""""
}
'''},
            expect_in=["g.com"],
        )


class NormalizeTests(unittest.TestCase):
    def test_normalize_host(self):
        cases = {
            "HTTPS://Example.COM:8080/path?q=1": "example.com",
            "sub.example.co.jp/a": "sub.example.co.jp",
            "https://$domain/x": None,
            "https://data.api.$domain": None,
            "example.com.": None,
            "foo.php": None,
            "not a host": None,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(gen.normalize_host(raw), expected)

    def test_deduplicate_suffixes(self):
        self.assertEqual(
            gen.deduplicate_suffixes(["a.example.com", "example.com", "b.example.com", "other.net"]),
            ["example.com", "other.net"],
        )

    def test_is_excluded(self):
        self.assertTrue(gen.is_excluded("images.weserv.nl"))
        self.assertTrue(gen.is_excluded("drive.google.com"))
        self.assertTrue(gen.is_excluded("kotatsu.intercept"))
        self.assertFalse(gen.is_excluded("manga.example.com"))


@unittest.skipUnless(os.environ.get("MIHOMO_BIN"), "requires MIHOMO_BIN")
class CliSmokeTests(unittest.TestCase):
    def test_main_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            site = root / gen.PARSER_SOURCE_RELATIVE_PATH / "sub"
            site.mkdir(parents=True)
            (site / "Smoke.kt").write_text(
                '''
class Smoke(ctx: Ctx) : PagedMangaParser(ctx, MangaParserSource.SMOKE, pageSize = 30) {
    override val configKeyDomain = ConfigKey.Domain("smoke.example.com")
    override val otherDomain = "chap.smoke.example.com"
}
''',
                encoding="utf-8",
            )
            yaml_out = root / "out.yaml"
            mrs_out = root / "out.mrs"
            rc = gen.main(
                [
                    "--source-root", str(root),
                    "--mihomo", os.environ["MIHOMO_BIN"],
                    "--output", str(yaml_out),
                    "--mrs-output", str(mrs_out),
                ]
            )
            self.assertEqual(rc, 0)
            payload = yaml_out.read_text(encoding="utf-8")
            self.assertIn("+.smoke.example.com", payload)
            self.assertTrue(mrs_out.is_file() and mrs_out.stat().st_size > 0)


if __name__ == "__main__":
    unittest.main()
