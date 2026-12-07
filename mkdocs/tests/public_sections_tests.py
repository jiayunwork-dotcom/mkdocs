#!/usr/bin/env python
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import textwrap
import unittest
from pathlib import Path

from mkdocs import utils
from mkdocs.commands import build
from mkdocs.exceptions import Abort, BuildError
from mkdocs.structure.public_sections import validate_private_sections
from mkdocs.tests.base import PathAssertionMixin, load_config


def _write(docs_dir: str, path: str, content: str) -> None:
    utils.write_file(content.encode('utf-8'), os.path.join(docs_dir, path))


INDEX_MD = textwrap.dedent('''\
    ---
    private_sections:
      - internal
      - nested
    ---
    # Title

    Visible intro with [self hidden](#internal) and [self public](#public).

    ## Public

    public content [cross hidden](other.md#secret) and [cross public](other.md#ok).

    ## Internal

    secret text [bad hidden link](does-not-exist.md#x).

    ### Nested

    nested secret

    ## Second Public

    more public text.

    > ## Quoted Heading

    quoted content

    ```
    ## Code Heading
    ```
    ''')

OTHER_MD = textwrap.dedent('''\
    ---
    private_sections:
      - secret
    ---
    # Other

    visible [to secret](#secret) and [to ok](#ok).

    ## Secret

    SECRET_MARKER

    ## Ok

    ok text
    ''')


class PublicSectionsBuildTests(PathAssertionMixin, unittest.TestCase):
    @contextlib.contextmanager
    def _build_site(self, files: dict, **overrides):

        with tempfile.TemporaryDirectory(
            prefix='mkdocs_test-'
        ) as docs_dir, tempfile.TemporaryDirectory(prefix='mkdocs_test-') as site_dir:

            for path, content in files.items():
                _write(docs_dir, path, content)
            overrides.setdefault('validation', {'links': {'anchors': 'warn'}})
            cfg = load_config(
                docs_dir=docs_dir,
                site_dir=site_dir,
                public_sections=True,
                use_directory_urls=False,
                plugins=['search'],
                **overrides,
            )
            build.build(cfg)
            yield Path(site_dir)

    def test_hidden_sections_removed_from_body(self):
        with self._build_site({'index.md': INDEX_MD, 'other.md': OTHER_MD}) as site_dir:
            index_html = (site_dir / 'index.html').read_text()

            self.assertIn('Visible intro', index_html)
            self.assertIn('id="public"', index_html)
            self.assertIn('Second Public', index_html)
            self.assertNotIn('Internal</h2>', index_html)
            self.assertNotIn('secret text', index_html)
            self.assertNotIn('nested secret', index_html)
            self.assertNotIn('Nested</h3>', index_html)
            # Block quotes and fenced code blocks do not delimit sections.
            self.assertIn('Quoted Heading', index_html)
            self.assertIn('Code Heading', index_html)

            other_html = (site_dir / 'other.html').read_text()
            self.assertNotIn('SECRET_MARKER', other_html)
            self.assertIn('ok text', other_html)

    def test_hidden_sections_removed_from_toc(self):
        with self._build_site({'index.md': INDEX_MD, 'other.md': OTHER_MD}) as site_dir:
            index_html = (site_dir / 'index.html').read_text()
            toc = index_html.split('id="toc-collapse"', 1)[1]

            self.assertIn('#public', toc)
            self.assertIn('#second-public', toc)
            self.assertNotIn('#internal', toc)
            self.assertNotIn('#nested', toc)
            # The quoted heading is a top-level TOC item but stays visible.
            self.assertIn('#quoted-heading', toc)

    def test_hidden_sections_removed_from_search_index(self):
        with self._build_site({'index.md': INDEX_MD, 'other.md': OTHER_MD}) as site_dir:
            index = json.loads((site_dir / 'search' / 'search_index.json').read_text())
            locations = {entry['location'] for entry in index['docs']}

            # Both the page record and every section record must exclude secrets.
            self.assertNotIn('index.html#internal', locations)
            self.assertNotIn('other.html#secret', locations)
            self.assertIn('index.html#public', locations)
            self.assertIn('other.html#ok', locations)
            for entry in index['docs']:
                self.assertNotIn('SECRET_MARKER', entry['text'])
                self.assertNotIn('secret text', entry['text'])
                self.assertNotIn('nested secret', entry['text'])

    def test_visible_link_to_hidden_anchor_loses_href(self):
        with self._build_site({'index.md': INDEX_MD, 'other.md': OTHER_MD}) as site_dir:
            index_html = (site_dir / 'index.html').read_text()

            # Same-page and cross-page links to hidden anchors keep their text but
            # lose their href; they are never redirected to a public heading.
            self.assertIn('<a>self hidden</a>', index_html)
            self.assertIn('<a>cross hidden</a>', index_html)
            # Links to public anchors are untouched.
            self.assertIn('href="#public"', index_html)
            self.assertIn('href="other.html#ok"', index_html)

            other_html = (site_dir / 'other.html').read_text()
            self.assertIn('<a>to secret</a>', other_html)
            self.assertIn('href="#ok"', other_html)

    def test_hidden_raw_html_anchors_and_query_fragments(self):
        files = {'index.md': textwrap.dedent('''\
                ---
                private_sections: [sec]
                ---
                # Title

                visible [raw anchor](#raw-id) and [query anchor](#sec?x=1)

                ## Sec

                <a id="raw-id">raw</a>

                <a name="named-anchor">named</a>

                text

                ## Public

                ok
                ''')}
        with self._build_site(files) as site_dir:
            html = (site_dir / 'index.html').read_text()
            # The links keep their text but lose their href, even when the
            # target is a raw-HTML anchor or the fragment carries a query.
            self.assertIn('<a>raw anchor</a>', html)
            self.assertIn('<a>query anchor</a>', html)
            self.assertNotIn('id="raw-id"', html)
            self.assertNotIn('name="named-anchor"', html)

    def test_duplicate_heading_keeps_regular_anchor_id(self):
        files = {'index.md': textwrap.dedent('''\
                ---
                private_sections: [thing]
                ---
                # Title

                ## Thing

                FIRST_SECRET

                ## Thing

                public second
                ''')}
        with self._build_site(files) as site_dir:
            html = (site_dir / 'index.html').read_text()
            # The public duplicate keeps the same ID it would have in a
            # regular build, and the hidden one disappears entirely.
            self.assertNotIn('id="thing"', html)
            self.assertIn('id="thing_1"', html)
            self.assertNotIn('FIRST_SECRET', html)

    def test_section_hidden_until_end_of_page(self):
        files = {'index.md': textwrap.dedent('''\
                ---
                private_sections: [last]
                ---
                # Title

                ## First

                visible

                ## Last

                tail secret
                ''')}
        with self._build_site(files) as site_dir:
            html = (site_dir / 'index.html').read_text()
            self.assertIn('visible', html)
            self.assertNotIn('tail secret', html)
            self.assertNotIn('id="last"', html)

    def test_setext_heading_is_a_section_boundary(self):
        files = {'index.md': textwrap.dedent('''\
                ---
                private_sections: [alpha]
                ---
                # Title

                intro

                Alpha
                -----

                ALPHA_SECRET

                ## Beta

                beta public

                Gamma
                -----

                gamma public
                ''')}
        with self._build_site(files) as site_dir:
            html = (site_dir / 'index.html').read_text()
            self.assertNotIn('ALPHA_SECRET', html)
            self.assertNotIn('id="alpha"', html)
            self.assertIn('id="beta"', html)
            self.assertIn('id="gamma"', html)

    def test_overlapping_ranges_union_is_hidden(self):
        files = {'index.md': textwrap.dedent('''\
                ---
                private_sections: [alpha, deeper, gamma]
                ---
                # Title

                intro

                ## Alpha

                alpha secret

                ### Deeper

                deeper secret

                ## Beta

                beta public

                ## Gamma

                gamma secret

                ### Gamma Child

                gamma child secret

                ## Delta

                delta public
                ''')}
        with self._build_site(files) as site_dir:
            html = (site_dir / 'index.html').read_text()
            self.assertIn('intro', html)
            self.assertIn('beta public', html)
            self.assertIn('delta public', html)
            for secret in (
                'alpha secret',
                'deeper secret',
                'gamma secret',
                'gamma child secret',
            ):
                self.assertNotIn(secret, html)

    def test_anchor_warnings_for_links_to_hidden_anchors(self):
        expected_fragments = (
            (
                "Doc file 'index.md' contains a link '#internal', "
                "but there is no such anchor on this page."
            ),
            (
                "Doc file 'index.md' contains a link 'other.md#secret', "
                "but the doc 'other.md' does not contain an anchor '#secret'."
            ),
            (
                "Doc file 'other.md' contains a link '#secret', "
                "but there is no such anchor on this page."
            ),
        )
        with self.assertLogs('mkdocs') as cm:
            with self._build_site({'index.md': INDEX_MD, 'other.md': OTHER_MD}):
                pass
        messages = '\n'.join(cm.output)
        for fragment in expected_fragments:
            self.assertIn(fragment, messages)

    def test_anchor_warning_level_ignore_is_silent(self):
        with self.assertNoLogs('mkdocs', level='WARNING'):
            with self._build_site(
                {'index.md': INDEX_MD, 'other.md': OTHER_MD},
                validation={'links': {'anchors': 'ignore'}},
            ):
                pass

    def test_strict_mode_aborts_on_hidden_anchor_links(self):
        with self.assertRaises(Abort):
            with self._build_site({'index.md': INDEX_MD, 'other.md': OTHER_MD}, strict=True):
                pass

    def test_links_inside_hidden_sections_are_not_checked(self):
        files = {'index.md': textwrap.dedent('''\
                ---
                private_sections: [sec]
                ---
                # Title

                ## Sec

                [missing page](no-such-page.md) and ![missing image](no-such.png)

                ## Public

                ok
                ''')}
        with self.assertNoLogs('mkdocs', level='WARNING'):
            with self._build_site(files):
                pass

    def test_dirty_public_build_aborts_before_writing(self):

        with tempfile.TemporaryDirectory(
            prefix='mkdocs_test-'
        ) as docs_dir, tempfile.TemporaryDirectory(prefix='mkdocs_test-') as site_dir:

            _write(docs_dir, 'index.md', '# Title\n')
            cfg = load_config(
                docs_dir=docs_dir,
                site_dir=site_dir,
                public_sections=True,
                use_directory_urls=False,
            )
            with self.assertRaises(Abort):
                build.build(cfg, dirty=True)
            # The build must fail before the site directory is written.
            self.assertPathNotExists(site_dir, 'index.html')

    def test_rebuild_in_same_directory_leaves_no_stale_content(self):

        with tempfile.TemporaryDirectory(
            prefix='mkdocs_test-'
        ) as docs_dir, tempfile.TemporaryDirectory(prefix='mkdocs_test-') as site_dir:

            for path, content in {'index.md': INDEX_MD, 'other.md': OTHER_MD}.items():
                _write(docs_dir, path, content)

            def cfg(**overrides):
                return load_config(
                    docs_dir=docs_dir,
                    site_dir=site_dir,
                    use_directory_urls=False,
                    plugins=['search'],
                    validation={'links': {'anchors': 'warn'}},
                    **overrides,
                )

            build.build(cfg(public_sections=True))
            self.assertNotIn('SECRET_MARKER', Path(site_dir, 'other.html').read_text())

            build.build(cfg(public_sections=False))
            self.assertIn('SECRET_MARKER', Path(site_dir, 'other.html').read_text())

            build.build(cfg(public_sections=True))
            self.assertNotIn('SECRET_MARKER', Path(site_dir, 'other.html').read_text())
            self.assertNotIn(
                'SECRET_MARKER', Path(site_dir, 'search', 'search_index.json').read_text()
            )

    def test_regular_build_ignores_private_sections_metadata(self):

        with tempfile.TemporaryDirectory(
            prefix='mkdocs_test-'
        ) as docs_dir, tempfile.TemporaryDirectory(prefix='mkdocs_test-') as site_dir:

            for path, content in {'index.md': INDEX_MD, 'other.md': OTHER_MD}.items():
                _write(docs_dir, path, content)
            cfg = load_config(docs_dir=docs_dir, site_dir=site_dir, use_directory_urls=False)
            build.build(cfg)
            other_html = Path(site_dir, 'other.html').read_text()
            self.assertIn('SECRET_MARKER', other_html)
            self.assertIn('id="secret"', other_html)

    def test_empty_private_sections_hides_nothing(self):
        files = {'index.md': textwrap.dedent('''\
                ---
                private_sections: []
                ---
                # Title

                ## Thing

                content
                ''')}
        with self._build_site(files) as site_dir:
            html = (site_dir / 'index.html').read_text()
            self.assertIn('id="thing"', html)
            self.assertIn('content', html)

    def test_missing_private_sections_hides_nothing(self):
        files = {'index.md': '# Title\n\n## Thing\n\ncontent\n'}
        with self._build_site(files) as site_dir:
            html = (site_dir / 'index.html').read_text()
            self.assertIn('id="thing"', html)


class PrivateSectionsValidationTests(PathAssertionMixin, unittest.TestCase):
    def _expect_abort(self, index_md: str):

        with tempfile.TemporaryDirectory(
            prefix='mkdocs_test-'
        ) as docs_dir, tempfile.TemporaryDirectory(prefix='mkdocs_test-') as site_dir:

            _write(docs_dir, 'index.md', index_md)
            cfg = load_config(
                docs_dir=docs_dir,
                site_dir=site_dir,
                public_sections=True,
                use_directory_urls=False,
            )
            with self.assertLogs('mkdocs', level='ERROR') as cm:
                with self.assertRaises(Abort):
                    build.build(cfg)
            # The source page path must be reported in the error.
            self.assertTrue(
                any('index.md' in line for line in cm.output),
                cm.output,
            )

    def test_not_a_list(self):
        self._expect_abort('---\nprivate_sections: nope\n---\n# Title\n\n## Sec\n\nx\n')

    def test_empty_string_item(self):
        self._expect_abort('---\nprivate_sections: [""]\n---\n# Title\n\n## Sec\n\nx\n')

    def test_non_string_item(self):
        self._expect_abort('---\nprivate_sections: [5]\n---\n# Title\n\n## Sec\n\nx\n')

    def test_hash_prefix(self):
        self._expect_abort('---\nprivate_sections: ["#sec"]\n---\n# Title\n\n## Sec\n\nx\n')

    def test_duplicate_entry(self):
        self._expect_abort('---\nprivate_sections: [sec, sec]\n---\n# Title\n\n## Sec\n\nx\n')

    def test_unknown_anchor(self):
        self._expect_abort('---\nprivate_sections: [missing]\n---\n# Title\n\n## Sec\n\nx\n')

    def test_h1_anchor_rejected(self):
        self._expect_abort('---\nprivate_sections: [title]\n---\n# Title\n\n## Sec\n\nx\n')

    def test_heading_inside_blockquote_rejected(self):
        self._expect_abort('---\nprivate_sections: [quoted]\n---\n# Title\n\n> ## Quoted\n\nx\n')

    def test_heading_inside_fence_rejected(self):
        self._expect_abort(
            '---\nprivate_sections: [code-heading]\n---\n# Title\n\n```\n## Code Heading\n```\n'
        )

    def test_validate_helper_directly(self):
        self.assertEqual(validate_private_sections(None, 'a.md'), [])
        self.assertEqual(validate_private_sections([], 'a.md'), [])
        self.assertEqual(validate_private_sections(['x', 'y'], 'a.md'), ['x', 'y'])
        for bad in ('str', 5, [''], ['#x'], ['x', 'x']):
            with self.assertRaises(BuildError):
                validate_private_sections(bad, 'a.md')
