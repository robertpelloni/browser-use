"""
Shared markdown extraction utilities for browser content processing.

This module provides a unified interface for extracting clean markdown from browser content,
used by both the tools service and page actor.

Key improvements over naive HTML-to-markdown:
1. Uses accessibility tree to identify main content vs boilerplate
2. Semantic JSON detection instead of arbitrary size thresholds
3. Structure-aware preprocessing that preserves tables, forms, lists
4. Extraction metadata for transparency about what was filtered
"""

import re
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING, Any

from browser_use.dom.content_filter import (
	find_main_content_root,
	is_spa_state_json,
)
from browser_use.dom.serializer.html_serializer import HTMLSerializer
from browser_use.dom.service import DomService
from browser_use.dom.views import MarkdownChunk

if TYPE_CHECKING:
	from browser_use.browser.session import BrowserSession
	from browser_use.browser.watchdogs.dom_watchdog import DOMWatchdog
	from browser_use.dom.views import MarkdownChunk


async def extract_clean_markdown(
	browser_session: 'BrowserSession | None' = None,
	dom_service: DomService | None = None,
	target_id: str | None = None,
	extract_links: bool = False,
	extract_images: bool = False,
) -> tuple[str, dict[str, Any]]:
	"""Extract clean markdown from browser content using enhanced DOM tree.

	This unified function can extract markdown using either a browser session (for tools service)
	or a DOM service with target ID (for page actor).

	Args:
	    browser_session: Browser session to extract content from (tools service path)
	    dom_service: DOM service instance (page actor path)
	    target_id: Target ID for the page (required when using dom_service)
	    extract_links: Whether to preserve links in markdown
	    extract_images: Whether to preserve inline image src URLs in markdown

	Returns:
		tuple: (clean_markdown_content, content_statistics)

	Raises:
		ValueError: If neither browser_session nor (dom_service + target_id) are provided
	"""
	# Import here to avoid circular imports
	from browser_use.tools.views import ExtractionMode

	if mode is None:
		mode = ExtractionMode.AUTO

	# Validate input parameters
	if browser_session is not None:
		if dom_service is not None or target_id is not None:
			raise ValueError('Cannot specify both browser_session and dom_service/target_id')
		# Browser session path (tools service)
		enhanced_dom_tree = await _get_enhanced_dom_tree_from_browser_session(browser_session)
		current_url = await browser_session.get_current_page_url()
		method = 'enhanced_dom_tree'
	elif dom_service is not None and target_id is not None:
		# DOM service path (page actor)
		enhanced_dom_tree, _ = await dom_service.get_dom_tree(target_id=target_id, all_frames=None)
		current_url = None
		method = 'dom_service'
	else:
		raise ValueError('Must provide either browser_session or both dom_service and target_id')

	# Try to find main content region using accessibility tree
	removed_regions: list[str] = []
	main_content_found = False

	if mode in (ExtractionMode.AUTO, ExtractionMode.MAIN_CONTENT):
		main_content_root = find_main_content_root(enhanced_dom_tree)
		if main_content_root is not None:
			main_content_found = True
			# Use main content root for extraction
			extraction_root = main_content_root
			removed_regions.append('Used main content region (skipped navigation, header, footer)')
		else:
			# Fall back to full page
			extraction_root = enhanced_dom_tree
			if mode == ExtractionMode.AUTO:
				removed_regions.append('No main content region found - using full page')
	else:
		extraction_root = enhanced_dom_tree

	# Use the HTML serializer with the enhanced DOM tree
	html_serializer = HTMLSerializer(extract_links=extract_links)
	page_html = html_serializer.serialize(extraction_root)

	original_html_length = len(page_html)

	# Use markdownify for clean markdown conversion
	from markdownify import markdownify as md

	# 'td', 'th', and headings are the only elements where markdownify sets the _inline context,
	# which causes img elements to be stripped to just alt text when keep_inline_images_in=[]
	_keep_inline_images_in = ['td', 'th', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'] if extract_images else []
	content = md(
		page_html,
		heading_style='ATX',  # Use # style headings
		strip=['script', 'style'],  # Remove these tags
		bullets='-',  # Use - for unordered lists
		code_language='',  # Don't add language to code blocks
		escape_asterisks=False,  # Don't escape asterisks (cleaner output)
		escape_underscores=False,  # Don't escape underscores (cleaner output)
		escape_misc=False,  # Don't escape other characters (cleaner output)
		autolinks=False,  # Don't convert URLs to <> format
		default_title=False,  # Don't add default title attributes
		keep_inline_images_in=_keep_inline_images_in,  # Include image src URLs when extract_images=True
	)

	initial_markdown_length = len(content)

	# Minimal cleanup - markdownify already does most of the work
	content = re.sub(r'%[0-9A-Fa-f]{2}', '', content)  # Remove any remaining URL encoding

	# Apply smart preprocessing to clean up content
	content, preprocess_stats = _preprocess_markdown_content(content, mode)

	final_filtered_length = len(content)

	# Build content statistics
	stats = {
		'method': method,
		'extraction_mode': mode.value if mode else 'auto',
		'original_html_chars': original_html_length,
		'initial_markdown_chars': initial_markdown_length,
		'filtered_chars_removed': preprocess_stats['chars_filtered'],
		'final_filtered_chars': final_filtered_length,
		'main_content_found': main_content_found,
		'removed_regions': removed_regions,
		'preprocessing': preprocess_stats,
	}

	# Add URL to stats if available
	if current_url:
		stats['url'] = current_url

	return content, stats


async def _get_enhanced_dom_tree_from_browser_session(browser_session: 'BrowserSession'):
	"""Get enhanced DOM tree from browser session via DOMWatchdog."""
	dom_watchdog: 'DOMWatchdog | None' = browser_session._dom_watchdog
	assert dom_watchdog is not None, 'DOMWatchdog not available'

	# Use cached enhanced DOM tree if available, otherwise build it
	if dom_watchdog.enhanced_dom_tree is not None:
		return dom_watchdog.enhanced_dom_tree

	# Build the enhanced DOM tree if not cached
	await dom_watchdog._build_dom_tree_without_highlights()
	enhanced_dom_tree = dom_watchdog.enhanced_dom_tree
	assert enhanced_dom_tree is not None, 'Enhanced DOM tree not available'

	return enhanced_dom_tree


# Legacy aliases removed - all code now uses the unified extract_clean_markdown function


def chunk_markdown_by_structure(
	content: str,
	max_chunk_size: int = 100_000,
	overlap_lines: int = 3,
) -> list['MarkdownChunk']:
	"""Split markdown content into structural chunks that never break tables, code blocks, or list items.

	Split priority: headers > double newlines (paragraphs) > table row boundaries > list items > sentences.
	Never splits inside: table rows, code blocks (```...```), list continuations.

	Args:
		content: Full markdown content.
		max_chunk_size: Maximum characters per chunk.
		overlap_lines: Number of lines to carry from end of previous chunk as context overlap.

	Returns:
		List of MarkdownChunk objects.
	"""
	from browser_use.dom.views import MarkdownChunk

	if len(content) <= max_chunk_size:
		return [
			MarkdownChunk(
				content=content,
				start_char=0,
				end_char=len(content),
				chunk_index=0,
				total_chunks=1,
			)
		]

	# Parse content into structural blocks
	blocks = _split_into_structural_blocks(content)

	chunks: list[MarkdownChunk] = []
	current_blocks: list[str] = []
	current_size = 0
	current_start = 0
	char_pos = 0
	table_header: str | None = None
	pending_overlap = ''

	for block in blocks:
		block_size = len(block)

		# If a single block exceeds max_chunk_size, force-split it at sentence boundaries
		if block_size > max_chunk_size:
			# Flush current accumulated blocks first
			if current_blocks:
				chunk_content = '\n\n'.join(current_blocks)
				chunks.append(
					MarkdownChunk(
						content=chunk_content,
						start_char=current_start,
						end_char=current_start + len(chunk_content),
						chunk_index=len(chunks),
						total_chunks=0,  # filled in later
						has_table_header=table_header is not None,
						overlap_prefix=pending_overlap,
					)
				)
				if overlap_lines > 0:
					last_lines = chunk_content.split('\n')
					pending_overlap = '\n'.join(last_lines[-overlap_lines:])
				current_blocks = []
				current_size = 0
				current_start = char_pos

			# Force-split the oversized block
			sub_chunks = _force_split_block(block, max_chunk_size)
			for sub in sub_chunks:
				chunks.append(
					MarkdownChunk(
						content=sub,
						start_char=char_pos,
						end_char=char_pos + len(sub),
						chunk_index=len(chunks),
						total_chunks=0,
						has_table_header=False,
						overlap_prefix=pending_overlap,
					)
				)
				if overlap_lines > 0:
					last_lines = sub.split('\n')
					pending_overlap = '\n'.join(last_lines[-overlap_lines:])
				char_pos += len(sub)
			continue

		# Would this block push us over the limit?
		separator_size = 2 if current_blocks else 0  # '\n\n' between blocks
		if current_size + separator_size + block_size > max_chunk_size and current_blocks:
			# Flush current chunk
			chunk_content = '\n\n'.join(current_blocks)

			chunks.append(
				MarkdownChunk(
					content=chunk_content,
					start_char=current_start,
					end_char=current_start + len(chunk_content),
					chunk_index=len(chunks),
					total_chunks=0,
					has_table_header=table_header is not None,
					overlap_prefix=pending_overlap,
				)
			)

			# Compute overlap for next chunk from this chunk's last N lines
			if overlap_lines > 0:
				last_lines = chunk_content.split('\n')
				pending_overlap = '\n'.join(last_lines[-overlap_lines:])
			else:
				pending_overlap = ''

			# Start new chunk
			current_blocks = []
			current_size = 0
			current_start = char_pos

			# Detect if the block is a table row — carry table header
			if _is_table_row(block) and table_header:
				current_blocks.append(table_header)
				current_size += len(table_header) + 2

		# Track table headers (first row + separator row pattern)
		if _is_table_header(block):
			table_header = block
		elif not _is_table_row(block):
			table_header = None

		current_blocks.append(block)
		current_size += block_size + (2 if len(current_blocks) > 1 else 0)
		char_pos += block_size + 2  # account for \n\n between blocks

	# Flush remaining
	if current_blocks:
		chunk_content = '\n\n'.join(current_blocks)
		chunks.append(
			MarkdownChunk(
				content=chunk_content,
				start_char=current_start,
				end_char=current_start + len(chunk_content),
				chunk_index=len(chunks),
				total_chunks=0,
				has_table_header=table_header is not None,
				overlap_prefix=pending_overlap,
			)
		)

	# Fill in total_chunks
	total = len(chunks)
	for chunk in chunks:
		chunk.total_chunks = total

	return chunks


def _split_into_structural_blocks(content: str) -> list[str]:
	"""Split markdown into structural blocks, keeping tables and code blocks intact.

	A "block" is one of:
	- A header line (# ...)
	- A paragraph (text separated by double newlines)
	- A complete table (all rows from | header to last | row)
	- A complete fenced code block (```...```)
	- A list block (contiguous list items)
	"""
	blocks: list[str] = []
	lines = content.split('\n')
	i = 0
	current_block_lines: list[str] = []

	while i < len(lines):
		line = lines[i]
		stripped = line.strip()

		# Fenced code block — consume until closing fence
		if stripped.startswith('```'):
			# Flush accumulated lines
			if current_block_lines:
				blocks.append('\n'.join(current_block_lines))
				current_block_lines = []

			code_lines = [line]
			i += 1
			while i < len(lines):
				code_lines.append(lines[i])
				if lines[i].strip().startswith('```') and len(code_lines) > 1:
					i += 1
					break
				i += 1
			blocks.append('\n'.join(code_lines))
			continue

		# Table block — consume contiguous rows starting with |
		if stripped.startswith('|'):
			if current_block_lines:
				blocks.append('\n'.join(current_block_lines))
				current_block_lines = []

			table_lines = [line]
			i += 1
			while i < len(lines) and lines[i].strip().startswith('|'):
				table_lines.append(lines[i])
				i += 1
			blocks.append('\n'.join(table_lines))
			continue

		# Header line — its own block
		if stripped.startswith('#'):
			if current_block_lines:
				blocks.append('\n'.join(current_block_lines))
				current_block_lines = []
			blocks.append(line)
			i += 1
			continue

		# List item — consume contiguous list block
		if _is_list_item(stripped):
			# Flush any non-list content accumulated before this list
			if current_block_lines and not _is_list_item(current_block_lines[-1].strip()):
				blocks.append('\n'.join(current_block_lines))
				current_block_lines = []

			list_lines = [line]
			i += 1
			while i < len(lines):
				next_line = lines[i]
				next_stripped = next_line.strip()
				if not next_stripped:
					# Blank line ends the list block
					break
				if _is_list_item(next_stripped):
					list_lines.append(next_line)
					i += 1
				elif next_line.startswith(('  ', '\t')):
					# Indented continuation line (part of current list item)
					list_lines.append(next_line)
					i += 1
				else:
					break
			blocks.append('\n'.join(list_lines))
			continue

		# Empty line — flush current paragraph block
		if not stripped:
			if current_block_lines:
				blocks.append('\n'.join(current_block_lines))
				current_block_lines = []
			i += 1
			continue

		# Regular content line — accumulate
		current_block_lines.append(line)
		i += 1

	# Flush remaining
	if current_block_lines:
		blocks.append('\n'.join(current_block_lines))

	return [b for b in blocks if b.strip()]


def _is_table_row(block: str) -> bool:
	"""Check if a block is a markdown table (rows starting with |)."""
	return block.strip().startswith('|')


def _is_table_header(block: str) -> bool:
	"""Check if a block looks like a table header (first row + separator row)."""
	lines = block.strip().split('\n')
	if len(lines) >= 2:
		return lines[0].strip().startswith('|') and '---' in lines[1]
	return False


def _is_list_item(line: str) -> bool:
	"""Check if a line starts a markdown list item (unordered or ordered)."""
	stripped = line.lstrip()
	if stripped.startswith(('- ', '* ', '+ ')):
		return True
	# Ordered list: digit(s) followed by . or ) and a space
	return bool(re.match(r'\d+[.)]\s', stripped))


def _force_split_block(block: str, max_size: int) -> list[str]:
	"""Force-split an oversized block at sentence/line boundaries."""
	if len(block) <= max_size:
		return [block]

	chunks: list[str] = []
	lines = block.split('\n')
	current: list[str] = []
	current_size = 0

	for line in lines:
		line_size = len(line) + 1  # +1 for newline
		if current_size + line_size > max_size and current:
			chunks.append('\n'.join(current))
			current = []
			current_size = 0
		current.append(line)
		current_size += line_size

	if current:
		chunks.append('\n'.join(current))

	return chunks


def _preprocess_markdown_content(content: str, max_newlines: int = 3) -> tuple[str, int]:
	"""
	Smart preprocessing of markdown output using semantic detection.

	Unlike the old approach that used arbitrary size thresholds (100 chars),
	this uses pattern detection to identify SPA state vs legitimate content.

	Args:
		content: Markdown content to filter
		mode: Extraction mode for context-aware filtering
		max_newlines: Maximum consecutive newlines to allow

	Returns:
		tuple: (filtered_content, preprocessing_stats)
	"""
	from browser_use.tools.views import ExtractionMode

	if mode is None:
		mode = ExtractionMode.AUTO

	original_length = len(content)
	stats: dict[str, Any] = {
		'json_blobs_removed': 0,
		'empty_lines_removed': 0,
		'whitespace_normalized': False,
		'chars_filtered': 0,
	}

	# Step 1: Remove JSON that looks like SPA framework state
	# Use semantic detection instead of size-based heuristics
	content, json_removed = _remove_spa_state_json(content)
	stats['json_blobs_removed'] = json_removed

	# Step 2: Compress consecutive newlines (4+ newlines become max_newlines)
	if '\n\n\n\n' in content:
		content = re.sub(r'\n{4,}', '\n' * max_newlines, content)
		stats['whitespace_normalized'] = True

	# Step 3: Remove lines that are only whitespace (but preserve structure)
	lines = content.split('\n')
	filtered_lines = []
	empty_count = 0

	for line in lines:
		stripped = line.strip()

		# Always keep non-empty lines
		if stripped:
			filtered_lines.append(line)
			continue

		# Keep some empty lines for structure (but not too many consecutive)
		if empty_count < 2:
			filtered_lines.append('')
			empty_count += 1
		else:
			stats['empty_lines_removed'] += 1

		# Reset counter on non-empty
		if stripped:
			empty_count = 0

	content = '\n'.join(filtered_lines)
	content = content.strip()

	chars_filtered = original_length - len(content)
	return content, chars_filtered


# ---------------------------------------------------------------------------
# Structure-aware markdown chunking
# ---------------------------------------------------------------------------


class _BlockType(Enum):
	HEADER = auto()
	CODE_FENCE = auto()
	TABLE = auto()
	LIST_ITEM = auto()
	PARAGRAPH = auto()
	BLANK = auto()


@dataclass(slots=True)
class _AtomicBlock:
	block_type: _BlockType
	lines: list[str]
	char_start: int  # offset in original content
	char_end: int  # offset in original content (exclusive)


_TABLE_ROW_RE = re.compile(r'^\s*\|.*\|\s*$')
_LIST_ITEM_RE = re.compile(r'^(\s*)([-*+]|\d+[.)]) ')
_LIST_CONTINUATION_RE = re.compile(r'^(\s{2,}|\t)')


def _parse_atomic_blocks(content: str) -> list[_AtomicBlock]:
	"""Phase 1: Walk lines, group into unsplittable blocks."""
	lines = content.split('\n')
	blocks: list[_AtomicBlock] = []
	i = 0
	offset = 0  # char offset tracking

	while i < len(lines):
		line = lines[i]
		line_len = len(line) + 1  # +1 for the newline we split on

		# BLANK
		if not line.strip():
			blocks.append(
				_AtomicBlock(
					block_type=_BlockType.BLANK,
					lines=[line],
					char_start=offset,
					char_end=offset + line_len,
				)
			)
			offset += line_len
			i += 1
			continue

		# CODE FENCE
		if line.strip().startswith('```'):
			fence_lines = [line]
			fence_end = offset + line_len
			i += 1
			# Consume until closing fence or EOF
			while i < len(lines):
				fence_line = lines[i]
				fence_line_len = len(fence_line) + 1
				fence_lines.append(fence_line)
				fence_end += fence_line_len
				i += 1
				if fence_line.strip().startswith('```') and len(fence_lines) > 1:
					break
			blocks.append(
				_AtomicBlock(
					block_type=_BlockType.CODE_FENCE,
					lines=fence_lines,
					char_start=offset,
					char_end=fence_end,
				)
			)
			offset = fence_end
			continue

		# HEADER
		if line.lstrip().startswith('#'):
			blocks.append(
				_AtomicBlock(
					block_type=_BlockType.HEADER,
					lines=[line],
					char_start=offset,
					char_end=offset + line_len,
				)
			)
			offset += line_len
			i += 1
			continue

		# TABLE (consecutive |...|  lines)
		# Header + separator row stay together; each data row is its own block
		if _TABLE_ROW_RE.match(line):
			# Collect header line
			header_lines = [line]
			header_end = offset + line_len
			i += 1
			# Check if next line is separator (contains ---)
			if i < len(lines) and _TABLE_ROW_RE.match(lines[i]) and '---' in lines[i]:
				sep = lines[i]
				sep_len = len(sep) + 1
				header_lines.append(sep)
				header_end += sep_len
				i += 1
			# Emit header+separator as one atomic block
			blocks.append(
				_AtomicBlock(
					block_type=_BlockType.TABLE,
					lines=header_lines,
					char_start=offset,
					char_end=header_end,
				)
			)
			offset = header_end
			# Each subsequent table row is its own TABLE block (splittable between rows)
			while i < len(lines) and _TABLE_ROW_RE.match(lines[i]):
				row = lines[i]
				row_len = len(row) + 1
				blocks.append(
					_AtomicBlock(
						block_type=_BlockType.TABLE,
						lines=[row],
						char_start=offset,
						char_end=offset + row_len,
					)
				)
				offset += row_len
				i += 1
			continue

		# LIST ITEM (with indented continuations)
		if _LIST_ITEM_RE.match(line):
			list_lines = [line]
			list_end = offset + line_len
			i += 1
			# Consume continuation lines (indented or blank between items)
			while i < len(lines):
				next_line = lines[i]
				next_len = len(next_line) + 1
				# Another list item at same or deeper indent → still part of this block
				if _LIST_ITEM_RE.match(next_line):
					list_lines.append(next_line)
					list_end += next_len
					i += 1
					continue
				# Indented continuation
				if next_line.strip() and _LIST_CONTINUATION_RE.match(next_line):
					list_lines.append(next_line)
					list_end += next_len
					i += 1
					continue
				break
			blocks.append(
				_AtomicBlock(
					block_type=_BlockType.LIST_ITEM,
					lines=list_lines,
					char_start=offset,
					char_end=list_end,
				)
			)
			offset = list_end
			continue

		# PARAGRAPH (everything else, up to next blank line)
		para_lines = [line]
		para_end = offset + line_len
		i += 1
		while i < len(lines) and lines[i].strip():
			# Stop if next line starts a different block type
			nl = lines[i]
			if nl.lstrip().startswith('#') or nl.strip().startswith('```') or _TABLE_ROW_RE.match(nl) or _LIST_ITEM_RE.match(nl):
				break
			nl_len = len(nl) + 1
			para_lines.append(nl)
			para_end += nl_len
			i += 1
		blocks.append(
			_AtomicBlock(
				block_type=_BlockType.PARAGRAPH,
				lines=para_lines,
				char_start=offset,
				char_end=para_end,
			)
		)
		offset = para_end

	# Fix last block char_end: content may not end with \n
	if blocks and content and not content.endswith('\n'):
		blocks[-1] = _AtomicBlock(
			block_type=blocks[-1].block_type,
			lines=blocks[-1].lines,
			char_start=blocks[-1].char_start,
			char_end=len(content),
		)

	return blocks


def _block_text(block: _AtomicBlock) -> str:
	return '\n'.join(block.lines)


def _get_table_header(block: _AtomicBlock) -> str | None:
	"""Extract table header + separator rows from a TABLE block."""
	assert block.block_type == _BlockType.TABLE
	if len(block.lines) < 2:
		return None
	# Header is first line, separator is second line (must contain ---)
	sep_line = block.lines[1]
	if '---' in sep_line or '- -' in sep_line:
		return block.lines[0] + '\n' + block.lines[1]
	return None


def chunk_markdown_by_structure(
	content: str,
	max_chunk_chars: int = 100_000,
	overlap_lines: int = 5,
	start_from_char: int = 0,
) -> list[MarkdownChunk]:
	"""Split markdown into structure-aware chunks.

	Algorithm:
	  Phase 1 — Parse atomic blocks (headers, code fences, tables, list items, paragraphs).
	  Phase 2 — Greedy chunk assembly: accumulate blocks until exceeding max_chunk_chars.
	            A single block exceeding the limit is allowed (soft limit).
	  Phase 3 — Build overlap prefixes for context carry between chunks.

	Args:
	    content: Full markdown string.
	    max_chunk_chars: Target maximum chars per chunk (soft limit for single blocks).
	    overlap_lines: Number of trailing lines from previous chunk to prepend.
	    start_from_char: Return chunks starting from the chunk that contains this offset.

	Returns:
	    List of MarkdownChunk. Empty if start_from_char is past end of content.
	"""
	if not content:
		return [
			MarkdownChunk(
				content='',
				chunk_index=0,
				total_chunks=1,
				char_offset_start=0,
				char_offset_end=0,
				overlap_prefix='',
				has_more=False,
			)
		]

	if start_from_char >= len(content):
		return []

	# Phase 1: parse atomic blocks
	blocks = _parse_atomic_blocks(content)
	if not blocks:
		return []

	# Phase 2: greedy chunk assembly with header-preferred splitting
	raw_chunks: list[list[_AtomicBlock]] = []
	current_chunk: list[_AtomicBlock] = []
	current_size = 0

	for block in blocks:
		block_size = block.char_end - block.char_start
		# If adding this block would exceed limit AND we already have content, emit chunk
		if current_size + block_size > max_chunk_chars and current_chunk:
			# Prefer splitting at a header boundary within the current chunk.
			# Scan backwards for the last HEADER block; if found and it wouldn't
			# create a tiny chunk (< 50% of limit), split right before it so the
			# header starts the next chunk for better semantic coherence.
			best_split = len(current_chunk)
			for j in range(len(current_chunk) - 1, 0, -1):
				if current_chunk[j].block_type == _BlockType.HEADER:
					prefix_size = sum(b.char_end - b.char_start for b in current_chunk[:j])
					if prefix_size >= max_chunk_chars * 0.5:
						best_split = j
						break
			raw_chunks.append(current_chunk[:best_split])
			# Carry remaining blocks (from the header onward) into the next chunk
			current_chunk = current_chunk[best_split:]
			current_size = sum(b.char_end - b.char_start for b in current_chunk)
		current_chunk.append(block)
		current_size += block_size

	if current_chunk:
		raw_chunks.append(current_chunk)

	total_chunks = len(raw_chunks)

	# Phase 3: build MarkdownChunk objects with overlap prefixes
	chunks: list[MarkdownChunk] = []
	# Track table header from previous chunk for table continuations
	prev_chunk_last_table_header: str | None = None

	for idx, chunk_blocks in enumerate(raw_chunks):
		chunk_text = '\n'.join(_block_text(b) for b in chunk_blocks)
		char_start = chunk_blocks[0].char_start
		char_end = chunk_blocks[-1].char_end

		# Build overlap prefix
		overlap = ''
		if idx > 0:
			prev_blocks = raw_chunks[idx - 1]
			prev_text = '\n'.join(_block_text(b) for b in prev_blocks)
			prev_lines = prev_text.split('\n')

			# Check if current chunk starts with a table continuation
			first_block = chunk_blocks[0]
			if first_block.block_type == _BlockType.TABLE and prev_chunk_last_table_header:
				# Always prepend table header for continuation
				trailing = prev_lines[-(overlap_lines):] if overlap_lines > 0 else []
				header_lines = prev_chunk_last_table_header.split('\n')
				# Deduplicate: don't repeat header lines if they're already in trailing
				combined = list(header_lines)
				for tl in trailing:
					if tl not in combined:
						combined.append(tl)
				overlap = '\n'.join(combined)
			elif overlap_lines > 0:
				overlap = '\n'.join(prev_lines[-(overlap_lines):])

		# Track table header from this chunk for next iteration.
		# Only overwrite if this chunk contains a new header+separator block;
		# otherwise preserve the previous header so tables spanning 3+ chunks
		# still get the header carried forward.
		for b in chunk_blocks:
			if b.block_type == _BlockType.TABLE:
				hdr = _get_table_header(b)
				if hdr is not None:
					prev_chunk_last_table_header = hdr

		has_more = idx < total_chunks - 1
		chunks.append(
			MarkdownChunk(
				content=chunk_text,
				chunk_index=idx,
				total_chunks=total_chunks,
				char_offset_start=char_start,
				char_offset_end=char_end,
				overlap_prefix=overlap,
				has_more=has_more,
			)
		)

	# Apply start_from_char filter: return chunks from the one containing that offset
	if start_from_char > 0:
		for i, chunk in enumerate(chunks):
			if chunk.char_offset_end > start_from_char:
				return chunks[i:]
		return []  # offset past all chunks

	return chunks
