"""
Support for the `public_sections` build mode.

In public mode, sections of a Markdown page can be hidden from the built site
by listing the anchor IDs of their headings in the page's `private_sections`
YAML metadata. The heavy lifting is implemented as Markdown treeprocessors that
run as part of the regular page rendering pipeline in `mkdocs.structure.pages`.
"""

from __future__ import annotations

import logging
import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

import markdown.treeprocessors
from markdown.util import ETX, STX

from mkdocs.exceptions import BuildError

if TYPE_CHECKING:
    from xml.etree import ElementTree as etree

    from mkdocs.config.defaults import MkDocsConfig
    from mkdocs.structure.files import Files
    from mkdocs.structure.pages import Page, _RelativePathTreeprocessor

log = logging.getLogger(__name__)

_HEADING_TAGS = tuple(f'h{level}' for level in range(2, 7))
"""Top-level Markdown headings that may delimit a private section."""

_HTML_PLACEHOLDER_RE = re.compile(re.escape(STX) + r'wzxhzdk:(\d+)' + re.escape(ETX))
"""Placeholders used by Python-Markdown for stashed raw HTML blocks."""


class _RawHTMLAnchorParser(HTMLParser):
    """Collect anchor IDs and link destinations declared in raw HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchor_ids: set[str] = set()
        self.link_hrefs: set[str] = set()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if anchor_id := attributes.get('id'):
            self.anchor_ids.add(anchor_id)
        if tag == 'a':
            if name := attributes.get('name'):
                self.anchor_ids.add(name)
            if (href := attributes.get('href')) is not None:
                self.link_hrefs.add(href)
        elif tag == 'img' and (src := attributes.get('src')) is not None:
            self.link_hrefs.add(src)


def _parse_raw_html(html: str) -> _RawHTMLAnchorParser:
    parser = _RawHTMLAnchorParser()
    parser.feed(html)
    parser.close()
    return parser


def _raw_html_anchor_ids(html: str) -> set[str]:
    return _parse_raw_html(html).anchor_ids


def _raw_html_link_hrefs(html: str) -> set[str]:
    return _parse_raw_html(html).link_hrefs


def validate_private_sections(meta: object, src_uri: str) -> list[str]:
    """Validate the `private_sections` page metadata and return it as a list of strings."""
    if meta is None:
        return []
    if not isinstance(meta, list):
        raise BuildError(
            f"Page '{src_uri}': the 'private_sections' metadata must be a list of anchor IDs, "
            f"but got a {type(meta).__name__}."
        )
    seen: set[str] = set()
    for item in meta:
        if not isinstance(item, str) or not item:
            raise BuildError(
                f"Page '{src_uri}': every item of the 'private_sections' metadata must be a "
                f"non-empty string, but got: {item!r}."
            )
        if item.startswith('#'):
            raise BuildError(
                f"Page '{src_uri}': the 'private_sections' anchor ID {item!r} must not start "
                f"with a '#' character."
            )
        if item in seen:
            raise BuildError(
                f"Page '{src_uri}': the 'private_sections' metadata contains the duplicate "
                f"anchor ID {item!r}."
            )
        seen.add(item)
    return list(meta)


def _filter_toc_tokens(toc_tokens, hidden_anchor_ids: set[str]) -> list:
    """Return toc tokens with hidden headings (and their children) dropped."""
    filtered = []
    for token in toc_tokens:
        if token['id'] in hidden_anchor_ids:
            continue
        token = dict(token)
        token['children'] = _filter_toc_tokens(token.get('children', ()), hidden_anchor_ids)
        filtered.append(token)
    return filtered


class PublicSectionsPrepareTreeprocessor(markdown.treeprocessors.Treeprocessor):
    """
    Plan the hidden sections before relative links are resolved.

    Runs right after the `toc` extension (and the relative-path treeprocessor is
    registered at a lower priority), so every heading already carries its final
    anchor ID, including the `_1` style suffixes of duplicate headings. Only
    headings that are direct children of the document root are considered:
    headings inside fenced code blocks never reach the tree, and headings inside
    block quotes or other containers are not top-level Markdown headings.
    """

    def __init__(
        self,
        page: Page,
        config: MkDocsConfig,
        relpath: _RelativePathTreeprocessor,
    ) -> None:
        self.page = page
        self.config = config
        self.relpath = relpath
        # Anchor IDs of every element hidden on this page.
        self.hidden_anchor_ids: set[str] = set()
        # Top-level tree elements that make up the hidden sections.
        self.hidden_elements: list[etree.Element] = []
        # Original (unresolved) hrefs of anchor links located inside the hidden
        # sections, used to skip them in the internal link checks.
        self.hidden_link_hrefs: set[str] = set()
        # Anchor IDs explicitly named by the page's `private_sections` metadata.
        self.private_heading_ids: set[str] = set()

    def run(self, root: etree.Element) -> etree.Element:
        page = self.page

        private_sections = validate_private_sections(
            page.meta.get('private_sections'), page.file.src_uri
        )
        self.private_heading_ids = set(private_sections)

        # Collect the top-level Markdown h2-h6 headings of this page. Headings
        # inside block quotes, lists or other containers are nested elements and
        # are therefore ignored; headings in fenced code blocks never reach the
        # tree at all.
        top_level_anchor_ids: set[str] = set()
        for element in root:
            if element.tag in _HEADING_TAGS and (heading_id := element.get('id')):
                top_level_anchor_ids.add(heading_id)

        for anchor_id in private_sections:
            if anchor_id not in top_level_anchor_ids:
                raise BuildError(
                    f"Page '{page.file.src_uri}': the 'private_sections' anchor "
                    f"'#{anchor_id}' does not match the anchor ID of any top-level "
                    f"Markdown h2-h6 heading of this page."
                )

        # Compute the hidden ranges with a stack of active section levels.
        # A private heading opens a range at its level; any subsequent top-level
        # h2-h6 heading of the same or a higher (smaller number) level closes
        # every range at that level or deeper. h1 headings never participate and
        # therefore never close a range. Overlapping ranges simply stack, so
        # their union stays hidden until all of them have ended.
        active_levels: list[int] = []
        for element in root:
            if element.tag in _HEADING_TAGS and (heading_id := element.get('id')):
                level = int(element.tag[1])
                active_levels = [lvl for lvl in active_levels if lvl < level]
                if heading_id in self.private_heading_ids:
                    active_levels.append(level)
            if active_levels:
                self.hidden_elements.append(element)

        for element in self.hidden_elements:
            for descendant in element.iter():
                if element_id := descendant.get('id'):
                    self.hidden_anchor_ids.add(element_id)
                if descendant.tag == 'a':
                    if anchor_name := descendant.get('name'):
                        self.hidden_anchor_ids.add(anchor_name)
                    if (href := descendant.get('href')) is not None:
                        self.hidden_link_hrefs.add(href)
                elif descendant.tag == 'img' and (src := descendant.get('src')) is not None:
                    self.hidden_link_hrefs.add(src)
                # Raw HTML blocks are stashed as placeholder text and therefore
                # invisible to the tree. Parse the stashed content to collect
                # any anchor IDs it declares.
                if descendant.text:
                    for placeholder in _HTML_PLACEHOLDER_RE.findall(descendant.text):
                        try:
                            stashed = self._md.htmlStash.rawHtmlBlocks[int(placeholder)]
                        except (ValueError, IndexError):  # pragma: no cover
                            continue
                        if not isinstance(stashed, str):
                            continue
                        self.hidden_anchor_ids.update(_raw_html_anchor_ids(stashed))
                        self.hidden_link_hrefs.update(_raw_html_link_hrefs(stashed))

        # Share the original hrefs of links within hidden sections with the
        # relative-path treeprocessor, which runs at a lower priority, so it
        # skips all link checks for them.
        if self.hidden_link_hrefs:
            self.relpath.hidden_link_hrefs = set(self.hidden_link_hrefs)

        return root

    def _register(self, md: markdown.Markdown) -> None:
        self._md = md
        # Right after the 'toc' treeprocessor (priority 5) and before 'relpath' (0).
        md.treeprocessors.register(self, "mkdocs_public_sections_prepare", priority=4)


class PublicSectionsApplyTreeprocessor(markdown.treeprocessors.Treeprocessor):
    """Apply the hidden-section plan after relative links were resolved."""

    def __init__(
        self,
        page: Page,
        prepare: PublicSectionsPrepareTreeprocessor,
        relpath: _RelativePathTreeprocessor,
    ) -> None:
        self.page = page
        self.prepare = prepare
        self.relpath = relpath
        self.root: etree.Element | None = None

    def run(self, root: etree.Element) -> etree.Element:
        prepare = self.prepare
        if not prepare.hidden_elements:
            self.root = root
            return root

        hidden_element_ids = {id(element) for element in prepare.hidden_elements}

        def is_hidden(element: etree.Element) -> bool:
            return any(id(parent) in hidden_element_ids for parent in element.iter())

        # Strip the href of links, in visible content, that point to a hidden
        # anchor of this same page. The displayed content is left untouched and
        # the link must not be redirected to a same-named public heading. A
        # possible query string inside the fragment (e.g. `#anchor?x=1`) is
        # ignored when matching the anchor.
        for element in root.iter('a'):
            if is_hidden(element):
                continue
            href = element.get('href')
            if href is None:
                continue
            scheme, netloc, path, query, anchor = urlsplit(href)
            if scheme or netloc or path:
                continue
            anchor_id = anchor.split('?', 1)[0]
            if anchor_id in prepare.hidden_anchor_ids:
                element.attrib.pop('href', None)

        for element in prepare.hidden_elements:
            root.remove(element)

        self.root = root
        return root

    def _register(self, md: markdown.Markdown) -> None:
        self._md = md
        # After the 'relpath' treeprocessor (priority 0).
        md.treeprocessors.register(self, "mkdocs_public_sections_apply", priority=-1)


def strip_cross_page_hidden_links(page: Page, files: Files) -> None:
    """
    Remove hrefs from links on `page` targeting hidden anchors of other pages.

    The rendered content of every page is already available at this point, so
    the hidden anchor sets of all target pages are known. Links to hidden
    anchors keep their displayed content and simply lose their `href`, and they
    remain registered for the regular missing-anchor validation.
    """
    apply_processor = page._public_sections_apply_processor
    if apply_processor is None or apply_processor.root is None:
        return
    relpath = apply_processor.relpath
    root = apply_processor.root

    # Every cross-file anchor link was recorded by the relative-path
    # treeprocessor as `{target_file: {anchor: original_link}}`. At this point
    # the target pages have all been rendered, so their hidden anchor sets are
    # known.
    for target_file, anchors in relpath.links_to_anchors.items():
        if target_file is page.file:
            continue
        target_page = target_file.page
        if target_page is None:
            continue
        hidden_anchors: set[str] = getattr(target_page, 'hidden_anchor_ids', set())
        if not hidden_anchors:
            continue
        for anchor, original_link in list(anchors.items()):
            if anchor not in hidden_anchors:
                continue
            element = _find_anchor_link_element(root, target_file, anchor)
            if element is None:
                continue
            element.attrib.pop('href', None)
            # The anchor is treated as missing, per `validation.links.anchors`.
            relpath.links_to_anchors.setdefault(target_file, {}).setdefault(anchor, original_link)


def _find_anchor_link_element(root: etree.Element, target_file, anchor: str):
    """Find the rendered `<a>` element pointing at `target_file`'s `anchor`."""
    for element in root.iter('a'):
        href = element.get('href')
        if href is None:
            continue
        scheme, netloc, path, query, href_anchor = urlsplit(href)
        if scheme or netloc or href_anchor != anchor:
            continue
        # The relative-path treeprocessor rewrote the link into a relative URL
        # of the target page; compare against the target's site URL.
        if path and _relative_url_matches(path, target_file.url):
            return element
    return None


def _relative_url_matches(path: str, target_url: str) -> bool:
    return urljoin('/', path).rstrip('/') == urljoin('/', target_url).rstrip('/')


def serialize_public_page(page: Page) -> str:
    """Re-serialize the filtered element tree and run the Markdown postprocessors."""
    apply_processor = page._public_sections_apply_processor
    assert apply_processor is not None and apply_processor.root is not None
    md = apply_processor._md
    output = md.serializer(apply_processor.root)
    if md.stripTopLevelTags:
        try:
            start = output.index(f'<{md.doc_tag}>') + len(md.doc_tag) + 2
            end = output.rindex(f'</{md.doc_tag}>')
            output = output[start:end].strip()
        except ValueError:  # pragma: no cover - mirrors Markdown.convert
            if output.strip().endswith(f'<{md.doc_tag} />'):
                output = ''
            else:
                raise
    for postprocessor in md.postprocessors:
        output = postprocessor.run(output)
    return output.strip()
