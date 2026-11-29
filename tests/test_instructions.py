from __future__ import annotations

import hashlib
import unittest

from projector import instructions


# One hash per template version. `check` compares a repository's block with the
# shipped text by the version in its begin marker, so a text change under the
# same version reads as a hand edit in every adopted repository. Changing the
# template therefore means bumping the version in its first line and pinning
# the new hash here; this test is what says so.
PINNED = {
    1: "af0cc51a4646f05d1570453cfb941d9e4fcecb272349387e784d87d5567598c4",
    2: "3037e13c821131396c4fa069607e37535d64a48ab8dba063ee337260deac4ae0",
    3: "29fe4f2f6610598f250a55c91dee55226555b92c6c71b0fc9c16d245073182fa",
    4: "8a5be21b0a353027b2193aa0eafc1f89ff4c619f9340ed7edf24795217771445",
    5: "b149c63490732eae4ea0f70ef4985642828298910c16070079ff07f0933af74a",
    6: "0b5e821b044698e0c71d5c50c54557f02f9dd005a2026c839672c278d2bae62e",
    7: "5bb17e8e2ff73a35d3d17d3c2bd9569271506811e832703c6592c0977f2e9e2e",
    8: "b02e721cceaaed2765131919283b94f4b60a2c10fa5407dce3f25a58ecd5a097",
    9: "c427d1e6effbc38103d89b576070ff2c7ad8b1d792e61a3fb3efb44351bb8172",
    10: "79ad714d61653a155a8d3ea8168ceb4f72bd1bd2e247a91abc4489cf3870324d",
    11: "76b426bb38c4943dfcf471b3b9aa958f36b988d766f153df5a120aa325a7db05",
    12: "63875baaa115d20fb8662ce521fdebf9bc7a10e84a4d0ea53698fd935d9b06f8",
    13: "d0a5ecaad619d65f4bf6f445cc85be91dddcdf13e2f776fdcefe0a2f26390150",
    14: "bca95d2b5719bb51c440f0b57164b8d1f93250d1125fed4c10ce642822a485cc",
    15: "a9536c8a7a967be5e79960a696693673cffb3fee2ee725107899b972019fc587",
    16: "44c6313380de5f8680ad1eac4af28aefdce465fffea9c9fb76c1036c922e8bd8",
    17: "6b8b4e673fac23dea0813c5b948d7ac865bbd7544e7f9cc37702bef0abed4be6",
    18: "26c080d4949f402c9bc966004641e5daa8cbf8ae197d108c8f9e00b98a7e89aa",
    19: "f087c2db4d63c3e424fed3ac40fcc3b0467000728d1d2f1055a4b3e8840ba69b",
    20: "15508339c9b61eb3d11d565b239c75898a2fb05f786edb614bfdeb488c4e7110",
    21: "88a3ad16a92c6294ab2a58b9d09befa3552cc7ebb7574bca7a48d34d0d529492",
    22: "b6613877cd18365eb5ad4f0f5f18ffd9cd4f4fc7972faa6611d72d66c1ac5000",
    23: "4e47752eec7802c1853e2ec50f151150c5442f0ac3be75dd127ab6b5398e3a52",
    24: "25089425a5295bb3e49bb31fe7001160ae9c4901657b2e2ee27567692a7cbe7e",
    25: "7d367a9dd46f6f7f3f521d3fcb7ac965a5077646fc4313916aed978c5ea013ce",
    26: "5990a5a0816123c43875a4a06b91f9d3a578681ccd18c1efbc267eaeb39c2d3d",
    27: "65a4a24ad3c4d3c407c9a1a83bcab815918a5b8beb9980c88b599ba97a515528",
    28: "ca55b66def7e6f4af758a4fb0edf229ec16fd30ec4793bfa991cb543175b141b",
    29: "f057c2028f62fb27b2846b4d73a522dd0bb97b0190945fcbb73bf0a9c51dfb67",
    30: "abc1ff1385e9c85377ab06d716d1118ce504637845d02a9249b3eba2faf13d57",
    31: "1f15d5b03db14f17ad4d09f2e1de72e4799ca19a057a2466f5f884f5c3ad25da",
    32: "3d7d344cdc97f0cf53bbe86a7701656347b19cc84559bd1f3a560de86c5d1cb5",
    33: "a44203f4af2c4f5acbf872b2b93ec9addc7cc776f1bfd3bdc2624e64ecc915ee",
    34: "313228863055649a10250c05e5e9f9567953d3c4f354107e2253d134c2e9b66a",
}


class TemplateTests(unittest.TestCase):
    def test_the_template_text_is_pinned_to_its_version(self) -> None:
        version = instructions.template_version()
        digest = hashlib.sha256(instructions.template().encode("utf-8")).hexdigest()
        self.assertIn(version, PINNED, "pin the new template version in PINNED")
        self.assertEqual(
            PINNED[version],
            digest,
            f"agents-block.md changed under version {version}: bump the version in its"
            " begin marker and pin the new hash",
        )

    def test_render_fills_in_the_projects_dir_and_is_what_check_compares(self) -> None:
        rendered = instructions.render("plans")
        self.assertIn("`plans/README.md`", rendered)
        self.assertNotIn(instructions.PLACEHOLDER, rendered)
        self.assertFalse(rendered.endswith("\n"))
        block = instructions.find_block(rendered + "\n")
        self.assertIsNotNone(block)
        self.assertTrue(instructions.block_matches(block, rendered))

    def test_render_keeps_the_ios_rules_only_for_a_repository_with_an_ios_app(self) -> None:
        without = instructions.render("docs/projects")
        with_ios = instructions.render("docs/projects", ios=True)
        for rendered in (without, with_ios):
            self.assertNotIn("{ios}", rendered)
            self.assertNotIn("{/ios}", rendered)
            self.assertNotIn("\n\n\n", rendered)
        self.assertNotIn("project ios", without)
        self.assertIn("This repository has an iOS app.", with_ios)
        self.assertIn("Prepare a test of the iOS app", with_ios)
        # Dropping the rules leaves the paragraphs around them one blank line apart.
        self.assertIn("is unavailable.\n\n### Projector skills\n", without)
        self.assertIn("unlocking the phone.\n\nWhen the person picks", without)
        self.assertEqual(without, instructions.render("docs/projects", ios=False))


class BlockTests(unittest.TestCase):
    def test_find_block_returns_none_for_a_file_without_markers(self) -> None:
        self.assertIsNone(instructions.find_block("# Rules\n\nBe kind.\n"))
        self.assertIsNone(instructions.find_block(""))

    def test_find_block_locates_one_block_and_reads_its_version(self) -> None:
        text = "# Rules\n\n<!-- projector:begin 7 -->\nbody\n<!-- projector:end -->\n\ntail\n"
        block = instructions.find_block(text)
        self.assertEqual(7, block.version)
        self.assertEqual("<!-- projector:begin 7 -->\nbody\n<!-- projector:end -->", block.text)
        self.assertEqual(text[block.start : block.end], block.text)

    def test_find_block_reads_crlf_files(self) -> None:
        text = "# Rules\r\n<!-- projector:begin 1 -->\r\nbody\r\n<!-- projector:end -->\r\n"
        block = instructions.find_block(text)
        self.assertEqual(1, block.version)
        self.assertTrue(instructions.block_matches(block, "<!-- projector:begin 1 -->\nbody\n<!-- projector:end -->"))

    def test_find_block_rejects_markers_that_are_not_one_pair(self) -> None:
        begin = "<!-- projector:begin 1 -->\n"
        end = "<!-- projector:end -->\n"
        for text, detail in (
            (begin + "body\n", "no end marker"),
            ("body\n" + end, "no begin marker"),
            (begin + end + begin + end, "more than one begin marker"),
            (begin + "body\n" + end + end, "more than one end marker"),
        ):
            with self.assertRaises(instructions.MalformedBlock, msg=text) as raised:
                instructions.find_block(text)
            self.assertIn(detail, str(raised.exception))

    def test_with_block_appends_after_one_blank_line_or_replaces_in_place(self) -> None:
        rendered = "<!-- projector:begin 2 -->\nnew\n<!-- projector:end -->"
        self.assertEqual(rendered + "\n", instructions.with_block("", rendered))
        self.assertEqual("# Rules\n\n" + rendered + "\n", instructions.with_block("# Rules", rendered))
        self.assertEqual("# Rules\n\n" + rendered + "\n", instructions.with_block("# Rules\n\n", rendered))
        old = "# Rules\n\n<!-- projector:begin 1 -->\nold\n<!-- projector:end -->\n\ntail\n"
        self.assertEqual("# Rules\n\n" + rendered + "\n\ntail\n", instructions.with_block(old, rendered))
        crlf = "# Rules\r\n\r\n<!-- projector:begin 1 -->\r\nold\r\n<!-- projector:end -->\r\n"
        self.assertEqual(
            "# Rules\r\n\r\n<!-- projector:begin 2 -->\r\nnew\r\n<!-- projector:end -->\r\n",
            instructions.with_block(crlf, rendered),
        )


class ImportTests(unittest.TestCase):
    def test_imports_are_recognized_where_claude_code_recognizes_them(self) -> None:
        for text in (
            "@AGENTS.md\n",
            "@AGENTS.md",
            "Read @AGENTS.md before making changes.\n",
            "See @./AGENTS.md for the rules\n",
            "- git workflow @AGENTS.md\n",
            "(@AGENTS.md)\n",
        ):
            self.assertTrue(instructions.imports_agents(text), text)

    def test_mentions_that_are_not_imports(self) -> None:
        for text in (
            "",
            "Read `@AGENTS.md` before making changes.\n",
            "```\n@AGENTS.md\n```\n",
            "~~~md\n@AGENTS.md\n~~~\n",
            "Mail someone@AGENTS.md about it.\n",
            "@AGENTS.md.bak\n",
            "@docs/AGENTS.md\n",
            "@OTHER.md\n",
        ):
            self.assertFalse(instructions.imports_agents(text), text)

    def test_an_unterminated_fence_hides_everything_after_it(self) -> None:
        self.assertFalse(instructions.imports_agents("```\n@AGENTS.md\n"))
        self.assertTrue(instructions.imports_agents("@AGENTS.md\n```\nignored\n"))


if __name__ == "__main__":
    unittest.main()
