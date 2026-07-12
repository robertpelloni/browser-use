import logging
from typing import Any, Generic, TypeVar

from pydantic import BaseModel

from browser_use.agent.views import ActionResult
from browser_use.browser import BrowserSession
from browser_use.filesystem.file_system import FileSystem
from browser_use.llm.base import BaseChatModel
from browser_use.observability import observe_debug
from browser_use.tools.registry.service import Registry
from browser_use.tools.upload import upload_file_action
from browser_use.tools.views import (
	ClickElementAction,
	ClickElementActionIndexOnly,
	CloseTabAction,
	DoneAction,
	EvaluateAction,
	ExtractAction,
	ExtractWithScriptAction,
	FindElementsAction,
	FindTextAction,
	GetDropdownOptionsAction,
	InputTextAction,
	NavigateAction,
	NoParamsAction,
	ReadFileAction,
	ReplaceFileAction,
	SaveAsPdfAction,
	ScreenshotAction,
	ScrollAction,
	SearchAction,
	SearchPageAction,
	SelectDropdownOptionAction,
	SendKeysAction,
	StructuredDoneInput,
	StructuredOutputAction,
	SwitchTabAction,
	UploadFileAction,
	WaitAction,
	WriteFileAction,
)

logger = logging.getLogger(__name__)

Context = TypeVar('Context')

T = TypeVar('T', bound=BaseModel)


class Tools(ToolsExecutionMixin, Generic[Context]):
	def __init__(
		self,
		exclude_actions: list[str] | None = None,
		output_model: type[T] | None = None,
		display_files_in_done_text: bool = True,
	):
		self.registry = Registry[Context](exclude_actions if exclude_actions is not None else list(self._DEFAULT_EXCLUDE_ACTIONS))
		self.display_files_in_done_text = display_files_in_done_text
		self._output_model: type[BaseModel] | None = output_model
		self._coordinate_clicking_enabled: bool = False
		from browser_use.tools.extraction.dedup import ResultDeduplicator
		from browser_use.tools.extraction.js_codegen import ScriptCache

		self._js_script_cache = ScriptCache()
		self._result_deduplicator = ResultDeduplicator()

		"""Register all default browser actions"""

		self._register_done_action(output_model)

		# Basic Navigation Actions
		@self.registry.action(
			'',
			param_model=SearchAction,
			terminates_sequence=True,
		)
		async def search(params: SearchAction, browser_session: BrowserSession):
			return await search_action(params, browser_session)

		@self.registry.action(
			'',
			param_model=NavigateAction,
			terminates_sequence=True,
		)
		async def navigate(params: NavigateAction, browser_session: BrowserSession):
			return await navigate_action(params, browser_session)

		@self.registry.action('Go back', param_model=NoParamsAction, terminates_sequence=True)
		async def go_back(_: NoParamsAction, browser_session: BrowserSession):
			return await go_back_action(browser_session)

		@self.registry.action('Wait for x seconds.', param_model=WaitAction)
		async def wait(params: WaitAction):
			return await wait_action(params)

		# Register click action (index-only by default)
		self._register_click_action()

		# async def _click_by_index(index: int, browser_session: BrowserSession) -> ActionResult:
		# 	try:
		# 		assert index != 0, (
		# 			'Cannot click on element with index 0. If there are no interactive elements use wait(), refresh(), etc. to troubleshoot'
		# 		)
		# 		# Look up the node from the selector map
		# 		node = await browser_session.get_element_by_index(index)
		# 		if node is None:
		# 			msg = f'Element index {index} not available - page may have changed. Try refreshing browser state.'
		# 			logger.warning(f'⚠️ {msg}')
		# 			return ActionResult(extracted_content=msg)

		# 		# Get description of clicked element
		# 		element_desc = get_click_description(node)

		# 		# Highlight the element being clicked (truly non-blocking)
		# 		create_task_with_error_handling(
		# 			browser_session.highlight_interaction_element(node), name='highlight_click_element', suppress_exceptions=True
		# 		)

		# 		event = browser_session.event_bus.dispatch(ClickElementEvent(node=node))
		# 		await event
		# 		# Wait for handler to complete and get any exception or metadata
		# 		click_metadata = await event.event_result(raise_if_any=True, raise_if_none=False)

		# 		# Check if result contains validation error (e.g., trying to click <select> or file input)
		# 		if isinstance(click_metadata, dict) and 'validation_error' in click_metadata:
		# 			error_msg = click_metadata['validation_error']
		# 			# If it's a select element, try to get dropdown options as a helpful shortcut
		# 			if 'Cannot click on <select> elements.' in error_msg:
		# 				try:
		# 					# Get element center coordinates from its bounding box
		# 					if node.absolute_position:
		# 						center_x = int(node.absolute_position.x + node.absolute_position.width / 2)
		# 						center_y = int(node.absolute_position.y + node.absolute_position.height / 2)
		# 						return await dropdown_options(
		# 							params=GetDropdownOptionsAction(coordinate_x=center_x, coordinate_y=center_y),
		# 							browser_session=browser_session
		# 						)
		# 				except Exception as dropdown_error:
		# 					logger.debug(
		# 						f'Failed to get dropdown options as shortcut during click on dropdown: {type(dropdown_error).__name__}: {dropdown_error}'
		# 					)
		# 			return ActionResult(error=error_msg)

		# 		# Build memory with element info
		# 		memory = f'Clicked {element_desc}'
		# 		logger.info(f'🖱️ {memory}')

		# 		# Include click coordinates in metadata if available
		# 		return ActionResult(
		# 			extracted_content=memory,
		# 			metadata=click_metadata if isinstance(click_metadata, dict) else None,
		# 		)
		# 	except BrowserError as e:
		# 		return handle_browser_error(e)
		# 	except Exception as e:
		# 		error_msg = f'Failed to click element {index}: {str(e)}'
		# 		return ActionResult(error=error_msg)

		@self.registry.action(
			'Input text into element by index. Clears existing text by default; pass text="" to clear only, or clear=False to append.',
			param_model=InputTextAction,
		)
		async def input(
			params: InputTextAction,
			browser_session: BrowserSession,
			has_sensitive_data: bool = False,
			sensitive_data: dict[str, str | dict[str, str]] | None = None,
		):
			return await input_text_action(
				params,
				browser_session,
				has_sensitive_data=has_sensitive_data,
				sensitive_data=sensitive_data,
			)

		@self.registry.action(
			'Upload a file to a file input element at coordinates.',
			param_model=UploadFileAction,
		)
		async def upload_file(
			params: UploadFileAction,
			browser_session: BrowserSession,
			available_file_paths: list[str],
			file_system: FileSystem,
		):
			return await upload_file_action(
				params,
				browser_session=browser_session,
				available_file_paths=available_file_paths,
				file_system=file_system,
			)

		# Tab Management Actions

		@self.registry.action(
			'Switch to another open tab by tab_id. Tab IDs are shown in browser state tabs list (last 4 chars of target_id). Use when you need to work with content in a different tab.',
			param_model=SwitchTabAction,
			terminates_sequence=True,
		)
		async def switch(params: SwitchTabAction, browser_session: BrowserSession):
			return await switch_tab_action(params, browser_session)

		@self.registry.action(
			'Close a tab by tab_id. Tab IDs are shown in browser state tabs list (last 4 chars of target_id). Use to clean up tabs you no longer need.',
			param_model=CloseTabAction,
		)
		async def close(params: CloseTabAction, browser_session: BrowserSession):
			return await close_tab_action(params, browser_session)

		@self.registry.action(
			"""LLM extracts structured data from page markdown. Use when: on right page, know what to extract, haven't called before on same page+query. Can't get interactive elements. Set extract_links=True for URLs. Set extract_images=True for image src URLs. Use start_from_char if previous extraction was truncated to extract data further down the page. When paginating across pages, pass already_collected with item identifiers (names/URLs) from prior pages to avoid duplicates.""",
			param_model=ExtractAction,
		)
		async def extract(
			params: ExtractAction,
			browser_session: BrowserSession,
			page_extraction_llm: BaseChatModel,
			file_system: FileSystem,
			extraction_schema: dict | None = None,
		):
			return await extract_action(
				params,
				browser_session=browser_session,
				page_extraction_llm=page_extraction_llm,
				file_system=file_system,
				extraction_schema=extraction_schema,
			)

			# Auto-enable extract_images if query contains image-related keywords
			_IMAGE_KEYWORDS = ['image', 'photo', 'picture', 'thumbnail', 'img url', 'image url', 'photo url', 'product image']
			if not extract_images and any(kw in query.lower() for kw in _IMAGE_KEYWORDS):
				extract_images = True

			# If the LLM didn't provide an output_schema, use the agent-injected extraction_schema
			if output_schema is None and extraction_schema is not None:
				output_schema = extraction_schema

			# Attempt to convert output_schema to a pydantic model upfront; fall back to free-text on failure
			structured_model: type[BaseModel] | None = None
			if output_schema is not None:
				try:
					from browser_use.tools.extraction.schema_utils import schema_dict_to_pydantic_model

					structured_model = schema_dict_to_pydantic_model(output_schema)
				except (ValueError, TypeError) as exc:
					logger.warning(f'Invalid output_schema, falling back to free-text extraction: {exc}')
					output_schema = None

		# 			# Extract clean markdown using the unified method
		# 			try:
		# 				from browser_use.dom.markdown_extractor import extract_clean_markdown

				content, content_stats = await extract_clean_markdown(
					browser_session=browser_session, extract_links=extract_links, extract_images=extract_images
				)

				# Add method info to stats
				content_stats['extraction_mode'] = mode.value if mode else 'auto'

			except Exception as e:
				raise RuntimeError(f'Could not extract structured content: {type(e).__name__}: {e}')

		# 			# Original content length for processing
		# 			final_filtered_length = content_stats['final_filtered_chars']

			# Structure-aware chunking replaces naive char-based truncation
			from browser_use.dom.markdown_extractor import chunk_markdown_by_structure

			chunks = chunk_markdown_by_structure(content, max_chunk_chars=MAX_CHAR_LIMIT, start_from_char=start_from_char)
			if not chunks:
				return ActionResult(
					error=f'start_from_char ({start_from_char}) exceeds content length {final_filtered_length} characters.'
				)
			chunk = chunks[0]
			content = chunk.content
			truncated = chunk.has_more

			# Prepend overlap context for continuation chunks (e.g. table headers)
			if chunk.overlap_prefix:
				content = chunk.overlap_prefix + '\n' + content

			# Use smart truncation that respects document structure
			content, truncation_info = smart_truncate(
				content=content,
				max_chars=MAX_CHAR_LIMIT,
				start_from=start_from_char,
			)

			# Check for truncation errors
			if 'error' in truncation_info:
				return ActionResult(error=truncation_info['error'])

			# Merge truncation info into stats
			content_stats.update(truncation_info)

			# Build stats summary
			stats_parts = [
				f'Extracted {total_text_chars:,} chars from {section_count} sections with {total_interactive} interactive elements',
			]
			if main_content_found:
				stats_parts.append('Main content region detected and used')
			if start_from_char > 0:
				content_stats['started_from_char'] = start_from_char
			if truncated:
				content_stats['truncated_at_char'] = chunk.char_offset_end
				content_stats['next_start_char'] = chunk.char_offset_end
				content_stats['chunk_index'] = chunk.chunk_index
				content_stats['total_chunks'] = chunk.total_chunks

		# 			# Add content statistics to the result
		# 			original_html_length = content_stats['original_html_chars']
		# 			initial_markdown_length = content_stats['initial_markdown_chars']
		# 			chars_filtered = content_stats['filtered_chars_removed']

			stats_summary = (
				f""" HTML chars → {initial_markdown_length:,} initial markdown → {final_filtered_length:,} filtered markdown"""
			)
			if start_from_char > 0:
				stats_summary += f' (started from char {start_from_char:,})'
			if truncated:
				chunk_info = f'chunk {chunk.chunk_index + 1} of {chunk.total_chunks}, '
				stats_summary += f' → {len(content):,} final chars ({chunk_info}use start_from_char={content_stats["next_start_char"]} to continue)'
			elif chars_filtered > 0:
				stats_summary += f' (filtered {chars_filtered:,} chars of noise)'

			# Sanitize surrogates from content to prevent UTF-8 encoding errors
			content = sanitize_surrogates(content)
			query = sanitize_surrogates(query)

			# --- Structured extraction path ---
			if structured_model is not None:
				assert output_schema is not None
				system_prompt = """
You are an expert at extracting structured data from the markdown of a webpage.

<input>
You will be given a query, a JSON Schema, and the markdown of a webpage that has been filtered to remove noise and advertising content.
</input>

<instructions>
- Extract ONLY information present in the webpage. Do not guess or fabricate values.
- Your response MUST conform to the provided JSON Schema exactly.
- If a required field's value cannot be found on the page, use null (if the schema allows it) or an empty string / empty array as appropriate.
- If the content was truncated, extract what is available from the visible portion.
- If <already_collected> items are provided, skip any items whose name/title/URL matches those listed — do not include duplicates.
</instructions>
""".strip()

				schema_json = json.dumps(output_schema, indent=2)
				already_collected_section = ''
				if already_collected:
					items_str = '\n'.join(f'- {item}' for item in already_collected[:100])
					already_collected_section = f'\n\n<already_collected>\nSkip items whose name/title/URL matches any of these already-collected identifiers:\n{items_str}\n</already_collected>'
				prompt = (
					f'<query>\n{query}\n</query>\n\n'
					f'<output_schema>\n{schema_json}\n</output_schema>\n\n'
					f'<content_stats>\n{stats_summary}\n</content_stats>\n\n'
					f'<webpage_content>\n{content}\n</webpage_content>' + already_collected_section
				)

				try:
					response = await asyncio.wait_for(
						page_extraction_llm.ainvoke(
							[SystemMessage(content=system_prompt), UserMessage(content=prompt)],
							output_format=structured_model,
						),
						timeout=120.0,
					)

					# response.completion is a pydantic model instance
					result_data: dict = response.completion.model_dump(mode='json')  # type: ignore[union-attr]
					result_json = json.dumps(result_data)

					current_url = await browser_session.get_current_page_url()
					extracted_content = f'<url>\n{current_url}\n</url>\n<query>\n{query}\n</query>\n<structured_result>\n{result_json}\n</structured_result>'

					from browser_use.tools.extraction.views import ExtractionResult

					extraction_meta = ExtractionResult(
						data=result_data,
						schema_used=output_schema,
						is_partial=truncated,
						source_url=current_url,
						content_stats=content_stats,
					)

					# Simple memory handling
					MAX_MEMORY_LENGTH = 10000
					if len(extracted_content) < MAX_MEMORY_LENGTH:
						memory = extracted_content
						include_extracted_content_only_once = False
					else:
						file_name = await file_system.save_extracted_content(extracted_content)
						memory = f'Query: {query}\nContent in {file_name} and once in <read_state>.'
						include_extracted_content_only_once = True

					logger.info(f'📄 {memory}')
					return ActionResult(
						extracted_content=extracted_content,
						include_extracted_content_only_once=include_extracted_content_only_once,
						long_term_memory=memory,
						metadata={'structured_extraction': True, 'extraction_result': extraction_meta.model_dump(mode='json')},
					)
				except Exception as e:
					logger.debug(f'Error in structured extraction: {e}')
					raise RuntimeError(str(e))

			# --- Free-text extraction path (default) ---
			system_prompt = """
You are an expert at extracting data from structured webpage content.

		# <input>
		# You will be given a query and the markdown of a webpage that has been filtered to remove noise and advertising content.
		# </input>

<instructions>
- You are tasked to extract information from the webpage that is relevant to the query.
- You should ONLY use the information available in the webpage to answer the query. Do not make up information or provide guess from your own knowledge.
- If the information relevant to the query is not available in the page, your response should mention that.
- If the query asks for all items, products, etc., make sure to directly list all of them.
- If the content was truncated and you need more information, note that the user can use start_from_char parameter to continue from where truncation occurred.
- If <already_collected> items are provided, exclude any results whose name/title/URL matches those already collected — do not include duplicates.
</instructions>

		# <output>
		# - Your output should present ALL the information relevant to the query in a concise way.
		# - Do not answer in conversational format - directly output the relevant information or that the information is unavailable.
		# </output>
		# """.strip()

			already_collected_section = ''
			if already_collected:
				items_str = '\n'.join(f'- {item}' for item in already_collected[:100])
				already_collected_section = f'\n\n<already_collected>\nSkip items whose name/title/URL matches any of these already-collected identifiers:\n{items_str}\n</already_collected>'
			prompt = (
				f'<query>\n{query}\n</query>\n\n<content_stats>\n{stats_summary}\n</content_stats>\n\n<webpage_content>\n{content}\n</webpage_content>'
				+ already_collected_section
			)

		# 			try:
		# 				response = await asyncio.wait_for(
		# 					page_extraction_llm.ainvoke([SystemMessage(content=system_prompt), UserMessage(content=prompt)]),
		# 					timeout=120.0,
		# 				)

		# 				current_url = await browser_session.get_current_page_url()
		# 				extracted_content = (
		# 					f'<url>\n{current_url}\n</url>\n<query>\n{query}\n</query>\n<result>\n{response.completion}\n</result>'
		# 				)

				# Simple memory handling
				MAX_MEMORY_LENGTH = 10000
				if len(extracted_content) < MAX_MEMORY_LENGTH:
					file_name = await file_system.save_extracted_content(extracted_content)
					memory = extracted_content + f'Saved in file: {file_name}'
					include_extracted_content_only_once = False
				else:
					file_name = await file_system.save_extracted_content(extracted_content)
					memory = f'Query: {query}\nContent in {file_name} and once in <read_state>. Preview: {extracted_content[:MAX_MEMORY_LENGTH]}...'
					include_extracted_content_only_once = True

		# 				logger.info(f'📄 {memory}')
		# 				return ActionResult(
		# 					extracted_content=extracted_content,
		# 					include_extracted_content_only_once=include_extracted_content_only_once,
		# 					long_term_memory=memory,
		# 				)
		# 			except Exception as e:
		# 				logger.debug(f'Error extracting content: {e}')
		# 				raise RuntimeError(str(e))

		# --- JS-codegen extraction ---

		@self.registry.action(
			"""Scrape many identical items from the DOM via generated JS (e.g. all rows of a data table, all products in a listing grid, all search results). Use when you need to collect a large set of repeated elements. Try search_page or find_elements first if they can answer the query.""",
			param_model=ExtractWithScriptAction,
		)
		async def extract_with_script(
			params: ExtractWithScriptAction,
			browser_session: BrowserSession,
			page_extraction_llm: BaseChatModel,
			file_system: FileSystem,
			extraction_schema: dict | None = None,
		):
			from browser_use.tools.extraction.js_codegen import js_codegen_extract

			query = params.query
			css_selector = params.css_selector
			output_schema: dict | None = params.output_schema

			# If the LLM didn't provide an output_schema, use the agent-injected extraction_schema
			if output_schema is None and extraction_schema is not None:
				output_schema = extraction_schema

			try:
				data, metadata = await js_codegen_extract(
					query=query,
					browser_session=browser_session,
					llm=page_extraction_llm,
					output_schema=output_schema,
					css_selector=css_selector,
					script_cache=self._js_script_cache,
					script_id=params.script_id,
				)

				# Dedup against previously seen items for this script
				script_id = metadata.get('script_id', '')
				duplicates_removed = 0
				total_seen = 0
				if script_id:
					data, duplicates_removed, total_seen = self._result_deduplicator.dedup(data, script_id)
					if duplicates_removed > 0:
						metadata['dedup'] = {'duplicates_removed': duplicates_removed, 'total_unique': total_seen}

				result_json = json.dumps(data, ensure_ascii=False) if not isinstance(data, str) else data
				current_url = metadata.get('source_url', '')

				# Include script_id in the result so the agent can reuse it on subsequent pages
				script_id_attr = f' script_id="{script_id}"' if script_id else ''

				# Probe for pagination / load-more controls so the agent knows there may be more data
				pagination_hint = ''
				try:
					cdp_session = await browser_session.get_or_create_cdp_session()
					pag_result = await cdp_session.cdp_client.send.Runtime.evaluate(
						params={'expression': _PAGINATION_PROBE_JS, 'returnByValue': True, 'awaitPromise': True},
						session_id=cdp_session.session_id,
					)
					pag_data = pag_result.get('result', {}).get('value')
					if isinstance(pag_data, dict) and pag_data.get('found'):
						hints = pag_data.get('hints', [])
						if hints:
							pagination_hint = '\n<pagination_hint>\n' + '\n'.join(hints) + '\n</pagination_hint>'
				except Exception:
					pass  # non-critical — just skip the hint

				# Add dedup annotation if duplicates were removed
				dedup_annotation = ''
				if duplicates_removed > 0:
					dedup_annotation = (
						f'\n<dedup_stats>'
						f'{duplicates_removed} duplicate(s) removed, '
						f'{total_seen} total unique item(s) across all pages'
						f'</dedup_stats>'
					)

				extracted_content = (
					f'<url>\n{current_url}\n</url>\n'
					f'<query>\n{query}\n</query>\n'
					f'<js_extraction_result{script_id_attr}>\n{result_json}\n</js_extraction_result>'
					f'{dedup_annotation}'
					f'{pagination_hint}'
				)

				# If save_to_file is set, append to file and return short confirmation
				if save_to_file:
					file_obj = file_system.get_file(save_to_file)
					if file_obj:
						await file_system.append_file(save_to_file, f'\n{response.completion}\n')
					else:
						await file_system.write_file(save_to_file, response.completion + '\n')
					line_count = len(response.completion.splitlines())
					memory = f'Extracted {line_count} lines from {current_url} and saved to {save_to_file}. Query: {query}'
					logger.info(f'📄 {memory}')
					return ActionResult(
						extracted_content=memory,
						include_extracted_content_only_once=False,
						long_term_memory=memory,
					)

				# Simple memory handling
				MAX_MEMORY_LENGTH = 10000
				if len(extracted_content) < MAX_MEMORY_LENGTH:
					memory = extracted_content
					include_extracted_content_only_once = False
				else:
					file_name = await file_system.save_extracted_content(extracted_content)
					memory = f'Query: {query}\nContent in {file_name} and once in <read_state>.'
					include_extracted_content_only_once = True

				logger.info(f'📄 JS extraction: {memory[:200]}')
				return ActionResult(
					extracted_content=extracted_content,
					include_extracted_content_only_once=include_extracted_content_only_once,
					long_term_memory=memory,
					metadata=metadata,
				)
			except asyncio.TimeoutError:
				error_msg = f'Timeout occurred while extracting data for query: "{query}". The page content may be too large or complex. Try using a more specific query or scrolling to find the relevant section.'
				logger.warning(error_msg)
				return ActionResult(
					error=error_msg,
					long_term_memory=f'Data extraction timed out for query: {query}'
				)
			except Exception as e:
				logger.debug(f'Error in JS-codegen extraction: {e}')
				raise RuntimeError(str(e))

		# --- Page search and exploration tools (zero LLM cost) ---

		@self.registry.action(
			"""Search page text for a pattern (like grep). Zero LLM cost, instant. Returns matches with surrounding context. Use to find specific text, verify content exists, or locate data on the page. Set regex=True for regex patterns. Use css_scope to search within a specific section.""",
			param_model=SearchPageAction,
		)
		async def search_page(params: SearchPageAction, browser_session: BrowserSession):
			return await search_page_action(params, browser_session)

		@self.registry.action(
			"""Query DOM elements by CSS selector (like find). Zero LLM cost, instant. Returns matching elements with tag, text, and attributes. Use to explore page structure, count items, get links/attributes. Use attributes=["href","src"] to extract specific attributes.""",
			param_model=FindElementsAction,
		)
		async def find_elements(params: FindElementsAction, browser_session: BrowserSession):
			return await find_elements_action(params, browser_session)

		@self.registry.action(
			"""Extract structured data from page using CSS selectors. Much faster and cheaper than extract for structured/tabular data. Uses querySelectorAll to find elements, then extracts specified attributes. Use "text" for innerText, "href" for links, or any HTML attribute. Set save_to_file to accumulate data across pages without consuming context. Returns JSON array of objects.""",
			param_model=ExtractDataAction,
		)
		async def extract_data(
			params: ExtractDataAction,
			browser_session: BrowserSession,
			file_system: FileSystem,
		):
			selector = params['selector'] if isinstance(params, dict) else params.selector
			attributes = params['attributes'] if isinstance(params, dict) else params.attributes
			save_to_file = params['save_to_file'] if isinstance(params, dict) else params.save_to_file
			max_results = params['max_results'] if isinstance(params, dict) else params.max_results

			# Build JavaScript to extract data using CSS selectors
			# The JS runs querySelectorAll and extracts requested attributes for each element
			attrs_js = json.dumps(attributes)
			js_code = f"""
(function() {{
	try {{
		const elements = document.querySelectorAll({json.dumps(selector)});
		const maxResults = {max_results};
		const attrs = {attrs_js};
		const results = [];
		const limit = Math.min(elements.length, maxResults);
		for (let i = 0; i < limit; i++) {{
			const el = elements[i];
			const row = {{}};
			for (const attr of attrs) {{
				if (attr === 'text') {{
					row['text'] = el.innerText ? el.innerText.trim() : '';
				}} else if (attr === 'html') {{
					row['html'] = el.innerHTML ? el.innerHTML.trim() : '';
				}} else {{
					row[attr] = el.getAttribute(attr) || '';
				}}
			}}
			results.push(row);
		}}
		return JSON.stringify({{
			total_on_page: elements.length,
			extracted: results.length,
			data: results
		}});
	}} catch(e) {{
		return JSON.stringify({{error: e.message}});
	}}
}})()
""".strip()

			try:
				cdp_session = await browser_session.get_or_create_cdp_session()
				result = await cdp_session.cdp_client.send.Runtime.evaluate(
					params={'expression': js_code, 'returnByValue': True, 'awaitPromise': True},
					session_id=cdp_session.session_id,
				)

				if result.get('exceptionDetails'):
					error_msg = f'extract_data JavaScript error: {result["exceptionDetails"].get("text", "Unknown")}'
					return ActionResult(error=error_msg)

				result_value = result.get('result', {}).get('value', '{}')
				if isinstance(result_value, str):
					parsed = json.loads(result_value)
				else:
					parsed = result_value

				if 'error' in parsed:
					return ActionResult(error=f'extract_data error: {parsed["error"]}')

				total_on_page = parsed.get('total_on_page', 0)
				extracted_count = parsed.get('extracted', 0)
				data = parsed.get('data', [])

				current_url = await browser_session.get_current_page_url()

				# If save_to_file is set, write data to file and return short confirmation
				if save_to_file and data:
					is_csv = save_to_file.endswith('.csv')
					is_jsonl = save_to_file.endswith('.jsonl')

					if is_csv:
						import csv
						import io

						output = io.StringIO()
						file_obj = file_system.get_file(save_to_file)
						# Write header only if file is new/empty
						write_header = file_obj is None or not file_obj.content.strip()
						writer = csv.DictWriter(output, fieldnames=data[0].keys())
						if write_header:
							writer.writeheader()
						writer.writerows(data)
						file_content = output.getvalue()
					elif is_jsonl:
						file_content = '\n'.join(json.dumps(row, ensure_ascii=False) for row in data) + '\n'
					else:
						file_content = json.dumps(data, ensure_ascii=False, indent=2) + '\n'

					file_obj = file_system.get_file(save_to_file)
					if file_obj:
						await file_system.append_file(save_to_file, file_content)
					else:
						await file_system.write_file(save_to_file, file_content)

					memory = f'Extracted {extracted_count} items (of {total_on_page} on page) from {current_url} using selector "{selector}" → saved to {save_to_file}'
					logger.info(f'📊 {memory}')
					return ActionResult(
						extracted_content=memory,
						include_extracted_content_only_once=False,
						long_term_memory=memory,
					)

				# No save_to_file: return data in context
				if not data:
					memory = f'No elements found matching selector "{selector}" on {current_url}'
					logger.info(f'📊 {memory}')
					return ActionResult(extracted_content=memory, long_term_memory=memory)

				# Format for context
				result_json = json.dumps(data, ensure_ascii=False, indent=2)
				extracted_content = f'Extracted {extracted_count} items (of {total_on_page} on page) from {current_url} using "{selector}":\n{result_json}'

				MAX_MEMORY_LENGTH = 10000
				if len(extracted_content) < MAX_MEMORY_LENGTH:
					memory = extracted_content
					include_once = False
				else:
					file_name = await file_system.save_extracted_content(extracted_content)
					memory = f'Extracted {extracted_count} items using "{selector}" → saved to {file_name} and in <read_state>'
					include_once = True

				logger.info(f'📊 {memory}')
				return ActionResult(
					extracted_content=extracted_content,
					include_extracted_content_only_once=include_once,
					long_term_memory=memory,
				)

			except Exception as e:
				logger.debug(f'Error in extract_data: {e}')
				raise RuntimeError(f'extract_data failed: {str(e)}')

		@self.registry.action(
			"""Scroll by pages. REQUIRED: down=True/False (True=scroll down, False=scroll up, default=True). Optional: pages=0.5-10.0 (default 1.0). Use index for scroll elements (dropdowns/custom UI). High pages (10) reaches bottom. Multi-page scrolls sequentially. Viewport-based height, fallback 1000px/page.""",
			param_model=ScrollAction,
		)
		async def scroll(params: ScrollAction, browser_session: BrowserSession):
			return await scroll_action(params, browser_session)

		@self.registry.action(
			'',
			param_model=SendKeysAction,
		)
		async def send_keys(params: SendKeysAction, browser_session: BrowserSession):
			return await send_keys_action(params, browser_session)

		@self.registry.action('Scroll to text.', param_model=FindTextAction)
		async def find_text(params: FindTextAction, browser_session: BrowserSession):  # type: ignore
			return await find_text_action(params, browser_session)

		@self.registry.action(
			'Take a screenshot of the current viewport. If file_name is provided, saves to that file and returns the path. '
			'Otherwise, screenshot is included in the next browser_state observation.',
			param_model=ScreenshotAction,
		)
		async def screenshot(
			params: ScreenshotAction,
			browser_session: BrowserSession,
			file_system: FileSystem,
		):
			return await take_screenshot_action(params, browser_session=browser_session, file_system=file_system)

		# PDF Actions

		@self.registry.action(
			'Save the current page as a PDF file. Returns the file path of the saved PDF. '
			'Use this to capture the full page content (including content below the fold) as a printable document.',
			param_model=SaveAsPdfAction,
		)
		async def save_as_pdf(
			params: SaveAsPdfAction,
			browser_session: BrowserSession,
			file_system: FileSystem,
		):
			return await save_as_pdf_action(params, browser_session=browser_session, file_system=file_system)

		# Dropdown Actions

		@self.registry.action(
			'Get all options from a dropdown at coordinates.',
			param_model=GetDropdownOptionsAction,
		)
		async def dropdown_options(params: GetDropdownOptionsAction, browser_session: BrowserSession):
			"""Get all options from a native dropdown or ARIA menu"""
			# Convert coordinates from LLM size to viewport size
			actual_x, actual_y = _convert_llm_coordinates_to_viewport(params.coordinate_x, params.coordinate_y, browser_session)

			# Get element at coordinates (no DOM tree needed!)
			node = await browser_session.get_dom_element_at_coordinates(actual_x, actual_y)
			if node is None:
				msg = await _element_not_found_error(params.index, browser_session)
				logger.warning(f'⚠️ {msg}')
				return ActionResult(error=msg)

			# For ARIA comboboxes, resolve the controlled element if options aren't direct descendants
			# Per ARIA spec, comboboxes reference their listbox via aria-controls or aria-owns
			controlled_node = None
			if node.attributes:
				controlled_ids_str = node.attributes.get('aria-controls') or node.attributes.get('aria-owns')
				if controlled_ids_str:
					for controlled_id in controlled_ids_str.split():
						# First try the selector map (for indexed interactive elements)
						controlled_index = await browser_session.get_index_by_id(controlled_id)
						if controlled_index is not None:
							controlled_node = await browser_session.get_element_by_index(controlled_index)
							break
						# Fallback: query DOM directly via CDP (for non-interactive portal containers)
						controlled_node = await browser_session.get_element_by_id_via_cdp(controlled_id)
						if controlled_node:
							break

			# Dispatch GetDropdownOptionsEvent to the event handler
			event = browser_session.event_bus.dispatch(GetDropdownOptionsEvent(node=node, controlled_node=controlled_node))
			dropdown_data = await event.event_result(timeout=3.0, raise_if_none=True, raise_if_any=True)

			if not dropdown_data:
				raise ValueError('Failed to get dropdown options - no data returned')

			# Use structured memory from the handler
			return ActionResult(
				extracted_content=dropdown_data['short_term_memory'],
				long_term_memory=dropdown_data['long_term_memory'],
				include_extracted_content_only_once=True,
			)

		@self.registry.action(
			'Set the option of a dropdown element at coordinates.',
			param_model=SelectDropdownOptionAction,
		)
		async def select_dropdown(params: SelectDropdownOptionAction, browser_session: BrowserSession):
			"""Select dropdown option by the text of the option you want to select"""
			# Convert coordinates from LLM size to viewport size
			actual_x, actual_y = _convert_llm_coordinates_to_viewport(params.coordinate_x, params.coordinate_y, browser_session)

			# Get element at coordinates (no DOM tree needed!)
			node = await browser_session.get_dom_element_at_coordinates(actual_x, actual_y)
			if node is None:
				msg = await _element_not_found_error(params.index, browser_session)
				logger.warning(f'⚠️ {msg}')
				return ActionResult(error=msg)

			# For ARIA comboboxes, resolve the controlled element if options aren't direct descendants
			# Per ARIA spec, comboboxes reference their listbox via aria-controls or aria-owns
			controlled_node = None
			if node.attributes:
				controlled_ids_str = node.attributes.get('aria-controls') or node.attributes.get('aria-owns')
				if controlled_ids_str:
					for controlled_id in controlled_ids_str.split():
						# First try the selector map (for indexed interactive elements)
						controlled_index = await browser_session.get_index_by_id(controlled_id)
						if controlled_index is not None:
							controlled_node = await browser_session.get_element_by_index(controlled_index)
							break
						# Fallback: query DOM directly via CDP (for non-interactive portal containers)
						controlled_node = await browser_session.get_element_by_id_via_cdp(controlled_id)
						if controlled_node:
							break

				# Dispatch SelectDropdownOptionEvent to the event handler
				from browser_use.browser.events import SelectDropdownOptionEvent

			event = browser_session.event_bus.dispatch(
				SelectDropdownOptionEvent(node=node, text=params.text, controlled_node=controlled_node)
			)
			selection_data = await event.event_result()

				if not selection_data:
					raise ValueError('Failed to select dropdown option - no data returned')

				# Check if the selection was successful
				if selection_data.get('success') == 'true':
					# Extract the message from the returned data
					msg = selection_data.get('message', f'Selected option: {params.text}')
					return ActionResult(
						extracted_content=msg,
						include_in_memory=True,
						long_term_memory=f"Selected dropdown option '{params.text}' at index {params.index}",
					)
				else:
					# Handle structured error response
					# TODO: raise BrowserError instead of returning ActionResult
					if 'short_term_memory' in selection_data and 'long_term_memory' in selection_data:
						return ActionResult(
							extracted_content=selection_data['short_term_memory'],
							long_term_memory=selection_data['long_term_memory'],
							include_extracted_content_only_once=True,
						)
					else:
						# Fallback to regular error
						error_msg = selection_data.get('error', f'Failed to select option: {params.text}')
						return ActionResult(error=error_msg)
			except Exception as e:
				# Provide more helpful error information for dropdown failures
				if 'not found' in str(e).lower() and 'index' in str(e).lower():
					error_msg = f'Dropdown element {params.index} not found. Verify the element still exists and is a valid dropdown.'
				elif 'option' in str(e).lower() and 'not found' in str(e).lower():
					error_msg = f'Option "{params.text}" not found in dropdown {params.index}. Try using get_dropdown_options first to see available options.'
				else:
					error_msg = f'Failed to select dropdown option "{params.text}" from element {params.index}: {str(e)}'

				logger.warning(f'Dropdown selection failed: {error_msg}')
				return ActionResult(
					error=error_msg,
					long_term_memory=f'Dropdown selection failed: {str(e)}'
				)

		# General CDP Actions
		@self.registry.action(
			'Execute general CDP actions with CSS selectors or XPath. Supports click, type, extract content, evaluate JavaScript, scroll to element, hover, and select text. Use this for elements that are not detected as interactive but you know should be clickable/interactable.',
			param_model=GeneralCDPAction,
		)
		async def execute_cdp_action(params: GeneralCDPAction, browser_session: BrowserSession):
			"""Execute a general CDP action using selectors."""
			try:
				cdp_session = await browser_session.get_or_create_cdp_session()
				
				# Helper function to safely escape strings for JavaScript
				def js_escape(s: str) -> str:
					"""Escape a string for safe use in JavaScript."""
					if s is None:
						return 'null'
					return json.dumps(s)
				
				# Helper function to wait for selector
				async def wait_for_selector_if_needed():
					if not params.wait_for_selector:
						return
					
					wait_script = f"""
					(function() {{
						const startTime = Date.now();
						const timeout = {params.timeout * 1000};
						
						function checkSelector() {{
							const element = document.querySelector({js_escape(params.selector)});
							if (element) {{
								return element;
							}}
							if (Date.now() - startTime > timeout) {{
								throw new Error('Selector timeout: ' + {js_escape(params.selector)});
							}}
							return null;
						}}
						
						return new Promise((resolve, reject) => {{
							function poll() {{
								try {{
									const element = checkSelector();
									if (element) {{
										resolve(element);
									}} else {{
										setTimeout(poll, 100);
									}}
								}} catch (error) {{
									reject(error);
								}}
							}}
							poll();
						}});
					}})();
					"""
					
					try:
						await cdp_session.cdp_client.send.Runtime.evaluate(
							params={'expression': wait_script, 'awaitPromise': True, 'returnByValue': False},
							session_id=cdp_session.session_id
						)
					except Exception as e:
						if 'timeout' in str(e).lower():
							raise BrowserError(f'Selector not found within {params.timeout}s: {params.selector}')
						raise

				# Execute the action based on type
				if params.action_type == 'click':
					await wait_for_selector_if_needed()
					
					click_script = f"""
					(function() {{
						const element = document.querySelector({js_escape(params.selector)});
						if (!element) throw new Error('Element not found: ' + {js_escape(params.selector)});
						
						// Scroll element into view
						element.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
						
						// Create and dispatch click event
						const rect = element.getBoundingClientRect();
						const clickEvent = new MouseEvent('click', {{
							view: window,
							bubbles: true,
							cancelable: true,
							clientX: rect.left + rect.width / 2,
							clientY: rect.top + rect.height / 2
						}});
						
						element.dispatchEvent(clickEvent);
						
						return {{
							success: true,
							coordinates: {{ x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 }},
							tagName: element.tagName,
							text: element.textContent?.trim() || ''
						}};
					}})();
					"""
					
					result = await cdp_session.cdp_client.send.Runtime.evaluate(
						params={'expression': click_script, 'returnByValue': True},
						session_id=cdp_session.session_id
					)
					
					click_result = result.get('result', {}).get('value', {})
					memory = f"Clicked element with selector '{params.selector}'"
					if click_result.get('text'):
						memory += f" (text: '{click_result['text'][:50]}...')"
					
					logger.info(f'🖱️ {memory}')
					return ActionResult(
						long_term_memory=memory,
						metadata=click_result
					)

				elif params.action_type == 'type':
					if not params.text:
						raise ValueError("Text parameter required for type action")
					
					await wait_for_selector_if_needed()
					
					type_script = f"""
					(function() {{
						const element = document.querySelector({js_escape(params.selector)});
						if (!element) throw new Error('Element not found: ' + {js_escape(params.selector)});
						
						// Focus the element
						element.focus();
						element.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
						
						// Clear existing content if it's an input
						if (element.tagName === 'INPUT' || element.tagName === 'TEXTAREA') {{
							element.value = '';
						}} else {{
							element.textContent = '';
						}}
						
						// Set the new text
						const textToType = {js_escape(params.text)};
						if (element.tagName === 'INPUT' || element.tagName === 'TEXTAREA') {{
							element.value = textToType;
							element.dispatchEvent(new Event('input', {{ bubbles: true }}));
							element.dispatchEvent(new Event('change', {{ bubbles: true }}));
						}} else {{
							element.textContent = textToType;
						}}
						
						return {{
							success: true,
							tagName: element.tagName,
							value: element.value || element.textContent
						}};
					}})();
					"""
					
					result = await cdp_session.cdp_client.send.Runtime.evaluate(
						params={'expression': type_script, 'returnByValue': True},
						session_id=cdp_session.session_id
					)
					
					type_result = result.get('result', {}).get('value', {})
					memory = f"Typed '{params.text}' into element with selector '{params.selector}'"
					
					logger.info(f'⌨️ {memory}')
					return ActionResult(
						long_term_memory=memory,
						metadata=type_result
					)

				elif params.action_type == 'extract':
					await wait_for_selector_if_needed()
					
					attribute = params.extract_attribute or 'textContent'
					multiple_str = 'true' if params.multiple else 'false'
					
					extract_script = f"""
					(function() {{
						const multiple = {multiple_str};
						const attribute = {js_escape(attribute)};
						
						if (multiple) {{
							const elements = document.querySelectorAll({js_escape(params.selector)});
							const results = [];
							elements.forEach((element, index) => {{
								let value;
								if (attribute === 'textContent') {{
									value = element.textContent?.trim() || '';
								}} else if (attribute === 'innerHTML') {{
									value = element.innerHTML;
								}} else if (attribute === 'outerHTML') {{
									value = element.outerHTML;
								}} else {{
									value = element.getAttribute(attribute) || '';
								}}
								results.push({{ index, value, tagName: element.tagName }});
							}});
							return {{ success: true, results, count: elements.length }};
						}} else {{
							const element = document.querySelector({js_escape(params.selector)});
							if (!element) throw new Error('Element not found: ' + {js_escape(params.selector)});
							
							let value;
							if (attribute === 'textContent') {{
								value = element.textContent?.trim() || '';
							}} else if (attribute === 'innerHTML') {{
								value = element.innerHTML;
							}} else if (attribute === 'outerHTML') {{
								value = element.outerHTML;
							}} else {{
								value = element.getAttribute(attribute) || '';
							}}
							
							return {{ success: true, value, tagName: element.tagName }};
						}}
					}})();
					"""
					
					result = await cdp_session.cdp_client.send.Runtime.evaluate(
						params={'expression': extract_script, 'returnByValue': True},
						session_id=cdp_session.session_id
					)
					
					extract_result = result.get('result', {}).get('value', {})
					
					if params.multiple:
						extracted_content = f"Extracted {extract_result.get('count', 0)} elements with selector '{params.selector}':\\n"
						for item in extract_result.get('results', []):
							extracted_content += f"- {item.get('tagName', 'Unknown')}: {item.get('value', '')[:100]}...\\n"
					else:
						extracted_content = f"Extracted from '{params.selector}': {extract_result.get('value', '')}"
					
					memory = f"Extracted {attribute} from selector '{params.selector}'"
					if params.multiple:
						memory += f" ({extract_result.get('count', 0)} elements)"
					
					logger.info(f'📄 {memory}')
					return ActionResult(
						extracted_content=extracted_content,
						long_term_memory=memory,
						metadata=extract_result
					)

				elif params.action_type == 'evaluate':
					if not params.script:
						raise ValueError("Script parameter required for evaluate action")
					
					result = await cdp_session.cdp_client.send.Runtime.evaluate(
						params={'expression': params.script, 'returnByValue': True},
						session_id=cdp_session.session_id
					)
					
					eval_result = result.get('result', {}).get('value')
					memory = f"Evaluated JavaScript: {params.script[:100]}..."
					
					logger.info(f'🔧 {memory}')
					return ActionResult(
						extracted_content=f"JavaScript result: {eval_result}",
						long_term_memory=memory,
						metadata={'result': eval_result}
					)

				elif params.action_type == 'scroll_to':
					await wait_for_selector_if_needed()
					
					scroll_script = f"""
					(function() {{
						const element = document.querySelector({js_escape(params.selector)});
						if (!element) throw new Error('Element not found: ' + {js_escape(params.selector)});
						
						const rect = element.getBoundingClientRect();
						const offsetY = {params.scroll_offset};
						
						element.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
						
						// Apply additional offset if specified
						if (offsetY !== 0) {{
							window.scrollBy(0, offsetY);
						}}
						
						return {{
							success: true,
							coordinates: {{ x: rect.left, y: rect.top }},
							tagName: element.tagName
						}};
					}})();
					"""
					
					result = await cdp_session.cdp_client.send.Runtime.evaluate(
						params={'expression': scroll_script, 'returnByValue': True},
						session_id=cdp_session.session_id
					)
					
					scroll_result = result.get('result', {}).get('value', {})
					memory = f"Scrolled to element with selector '{params.selector}'"
					
					logger.info(f'🔍 {memory}')
					return ActionResult(
						long_term_memory=memory,
						metadata=scroll_result
					)

				elif params.action_type == 'hover':
					await wait_for_selector_if_needed()
					
					hover_script = f"""
					(function() {{
						const element = document.querySelector({js_escape(params.selector)});
						if (!element) throw new Error('Element not found: ' + {js_escape(params.selector)});
						
						// Scroll element into view
						element.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
						
						// Create and dispatch mouse events
						const rect = element.getBoundingClientRect();
						const centerX = rect.left + rect.width / 2;
						const centerY = rect.top + rect.height / 2;
						
						const mouseEnterEvent = new MouseEvent('mouseenter', {{
							view: window,
							bubbles: true,
							cancelable: true,
							clientX: centerX,
							clientY: centerY
						}});
						
						const mouseOverEvent = new MouseEvent('mouseover', {{
							view: window,
							bubbles: true,
							cancelable: true,
							clientX: centerX,
							clientY: centerY
						}});
						
						element.dispatchEvent(mouseEnterEvent);
						element.dispatchEvent(mouseOverEvent);
						
						return {{
							success: true,
							coordinates: {{ x: centerX, y: centerY }},
							tagName: element.tagName
						}};
					}})();
					"""
					
					result = await cdp_session.cdp_client.send.Runtime.evaluate(
						params={'expression': hover_script, 'returnByValue': True},
						session_id=cdp_session.session_id
					)
					
					hover_result = result.get('result', {}).get('value', {})
					memory = f"Hovered over element with selector '{params.selector}'"
					
					logger.info(f'👆 {memory}')
					return ActionResult(
						long_term_memory=memory,
						metadata=hover_result
					)

				elif params.action_type == 'select':
					if not params.text:
						raise ValueError("Text parameter required for select action")
					
					await wait_for_selector_if_needed()
					
					select_script = f"""
					(function() {{
						const element = document.querySelector({js_escape(params.selector)});
						if (!element) throw new Error('Element not found: ' + {js_escape(params.selector)});
						
						const textToSelect = {js_escape(params.text)};
						
						// Handle different selection methods
						if (element.tagName === 'SELECT') {{
							// For select elements, find and select option
							const options = Array.from(element.options);
							const option = options.find(opt => 
								opt.text === textToSelect || 
								opt.value === textToSelect ||
								opt.text.includes(textToSelect)
							);
							
							if (option) {{
								option.selected = true;
								element.dispatchEvent(new Event('change', {{ bubbles: true }}));
								return {{ success: true, selectedText: option.text, selectedValue: option.value }};
							}} else {{
								throw new Error('Option not found: ' + textToSelect);
							}}
						}} else {{
							// For text selection in other elements
							const range = document.createRange();
							const selection = window.getSelection();
							
							// Find text node containing the target text
							function findTextNode(node, text) {{
								if (node.nodeType === Node.TEXT_NODE && node.textContent.includes(text)) {{
									return node;
								}}
								for (let child of node.childNodes) {{
									const result = findTextNode(child, text);
									if (result) return result;
								}}
								return null;
							}}
							
							const textNode = findTextNode(element, textToSelect);
							if (textNode) {{
								const startIndex = textNode.textContent.indexOf(textToSelect);
								range.setStart(textNode, startIndex);
								range.setEnd(textNode, startIndex + textToSelect.length);
								
								selection.removeAllRanges();
								selection.addRange(range);
								
								return {{ success: true, selectedText: textToSelect }};
							}} else {{
								throw new Error('Text not found for selection: ' + textToSelect);
							}}
						}}
					}})();
					"""
					
					result = await cdp_session.cdp_client.send.Runtime.evaluate(
						params={'expression': select_script, 'returnByValue': True},
						session_id=cdp_session.session_id
					)
					
					select_result = result.get('result', {}).get('value', {})
					memory = f"Selected '{params.text}' in element with selector '{params.selector}'"
					
					logger.info(f'✅ {memory}')
					return ActionResult(
						long_term_memory=memory,
						metadata=select_result
					)

				else:
					raise ValueError(f"Unsupported action type: {params.action_type}")

			except BrowserError:
				raise
			except Exception as e:
				error_msg = f"Failed to execute CDP action '{params.action_type}' with selector '{params.selector}': {str(e)}"
				logger.error(error_msg)
				return ActionResult(error=error_msg)

		# File System Actions

		@self.registry.action(
			'Write content to a file. By default this OVERWRITES the entire file - use append=true to add to an existing file, or use replace_file for targeted edits within a file. '
			'FILENAME RULES: Use only letters, numbers, underscores, hyphens, dots, parentheses. Spaces are auto-converted to hyphens. '
			'SUPPORTED EXTENSIONS: .txt, .md, .json, .jsonl, .csv, .html, .xml, .pdf, .docx. '
			'CANNOT write binary/image files (.png, .jpg, .mp4, etc.) - do not attempt to save screenshots as files. '
			'For PDF files, write content in markdown format and it will be auto-converted to PDF.',
			param_model=WriteFileAction,
		)
		async def write_file(params: WriteFileAction, file_system: FileSystem):
			return await write_file_action(params, file_system)

		@self.registry.action(
			'Replace specific text within a file by searching for old_str and replacing with new_str. Use this for targeted edits like updating todo checkboxes or modifying specific lines without rewriting the entire file.',
			param_model=ReplaceFileAction,
		)
		async def replace_file(params: ReplaceFileAction, file_system: FileSystem):
			return await replace_file_action(params, file_system)

		@self.registry.action(
			'Read the complete content of a file. Use this to view file contents before editing or to retrieve data from files. Supports text files (txt, md, json, csv, jsonl), documents (pdf, docx), and images (jpg, png).',
			param_model=ReadFileAction,
		)
		async def read_file(params: ReadFileAction, available_file_paths: list[str], file_system: FileSystem):
			return await read_file_action(params, available_file_paths=available_file_paths, file_system=file_system)

		# Intelligent content reading

		@self.registry.action(
			'Intelligently read long content to find specific information. Works on current page (source="page") or files. For large content, uses search to identify relevant sections. Best for long articles, documents, or any content where you know what you are looking for.',
			param_model=ReadContentAction,
		)
		async def read_long_content(
			params: ReadContentAction,
			browser_session: BrowserSession,
			page_extraction_llm: BaseChatModel,
			available_file_paths: list[str],
		):
			import re

			from browser_use.llm.messages import UserMessage

			goal = params.goal
			context = params.context
			source = params.source
			max_chars = 50000

			async def extract_search_terms(goal: str, context: str) -> list[str]:
				"""Use LLM to extract search terms from goal."""
				prompt = f"""Extract 3-5 key search terms from this goal that would help find relevant sections.
Return only the terms, one per line, no numbering or bullets.

Goal: {goal}

Context: {context}"""
				response = await page_extraction_llm.ainvoke([UserMessage(content=prompt)])
				return [term.strip() for term in response.completion.strip().split('\n') if term.strip()][:5]

			def search_text(content: str, pattern: str, context_chars: int = 100) -> list[dict]:
				"""Search content for pattern, return matches with positions."""
				try:
					regex = re.compile(pattern, re.IGNORECASE)
				except re.error:
					regex = re.compile(re.escape(pattern), re.IGNORECASE)

				matches = []
				for match in regex.finditer(content):
					start = max(0, match.start() - context_chars)
					end = min(len(content), match.end() + context_chars)
					matches.append({
						'position': match.start(),
						'snippet': content[start:end],
					})
				return matches

			def chunk_content(content: str, chunk_size: int = 2000) -> list[dict]:
				"""Split content into chunks with positions."""
				chunks = []
				for i in range(0, len(content), chunk_size):
					chunks.append({
						'start': i,
						'end': min(i + chunk_size, len(content)),
						'text': content[i:i + chunk_size],
					})
				return chunks

			try:
				if source.lower() == 'page':
					# Read from current webpage
					from browser_use.dom.markdown_extractor import extract_clean_markdown

					# Clear DOM cache and wait for page to settle before extracting
					if browser_session._dom_watchdog:
						browser_session._dom_watchdog.clear_cache()

					wait_time = browser_session.browser_profile.wait_for_network_idle_page_load_time
					await asyncio.sleep(wait_time)

					content, _ = await extract_clean_markdown(browser_session=browser_session, extract_links=False)
					source_name = 'current page'

					if not content:
						return ActionResult(
							extracted_content='Error: No page content available',
							long_term_memory='Failed to read page: no content',
						)

				else:
					# Read from file
					file_path = source

					if available_file_paths and file_path in available_file_paths:
						pass
					elif not os.path.isabs(file_path):
						return ActionResult(
							extracted_content=f'Error: File path must be absolute or in available_file_paths: {file_path}',
							long_term_memory='Failed to read: invalid path',
						)

					if not os.path.exists(file_path):
						return ActionResult(
							extracted_content=f'Error: File not found: {file_path}',
							long_term_memory='Failed to read: file not found',
						)

					ext = os.path.splitext(file_path)[1].lower()
					source_name = os.path.basename(file_path)

					if ext == '.pdf':
						# Read PDF directly using pypdf
						import pypdf

						reader = pypdf.PdfReader(file_path)
						num_pages = len(reader.pages)

						# Extract all page text
						page_texts: list[str] = []
						total_chars = 0
						for page in reader.pages:
							text = page.extract_text() or ''
							page_texts.append(text)
							total_chars += len(text)

						# If PDF is small enough, return it all
						if total_chars <= max_chars:
							content_parts = []
							for i, text in enumerate(page_texts, 1):
								if text.strip():
									content_parts.append(f'--- Page {i} ---\n{text}')
							content = '\n\n'.join(content_parts)

							memory = f'Read {source_name} ({num_pages} pages, {total_chars:,} chars) for goal: {goal[:50]}'
							logger.info(f'📄 {memory}')
							return ActionResult(
								extracted_content=f'PDF: {source_name} ({num_pages} pages)\n\n{content}',
								long_term_memory=memory,
								include_extracted_content_only_once=True,
							)

						# PDF too large - use intelligent extraction
						logger.info(f'PDF has {total_chars:,} chars across {num_pages} pages, using intelligent extraction')

						# Extract search terms from goal
						search_terms = await extract_search_terms(goal, context)

						# Search and score pages by relevance
						page_scores: dict[int, int] = {}  # 1-indexed page -> score
						for term in search_terms:
							try:
								term_pattern = re.compile(re.escape(term), re.IGNORECASE)
							except re.error:
								continue
							for i, text in enumerate(page_texts, 1):
								if term_pattern.search(text):
									page_scores[i] = page_scores.get(i, 0) + 1

						# Select pages: always include page 1, then most relevant
						pages_to_read = [1]
						sorted_pages = sorted(page_scores.items(), key=lambda x: -x[1])
						for page_num, _ in sorted_pages:
							if page_num not in pages_to_read:
								pages_to_read.append(page_num)

						# Build result respecting char limit
						content_parts = []
						chars_used = 0
						pages_included = []
						for page_num in sorted(set(pages_to_read)):
							text = page_texts[page_num - 1]
							page_content = f'--- Page {page_num} ---\n{text}'
							if chars_used + len(page_content) > max_chars:
								break
							content_parts.append(page_content)
							chars_used += len(page_content)
							pages_included.append(page_num)

						content = '\n\n'.join(content_parts)
						memory = f'Read {source_name} ({len(pages_included)} relevant pages of {num_pages}) for goal: {goal[:50]}'
						logger.info(f'📄 {memory}')
						return ActionResult(
							extracted_content=f'PDF: {source_name} ({num_pages} pages, showing {len(pages_included)} relevant)\n\n{content}',
							long_term_memory=memory,
							include_extracted_content_only_once=True,
						)

					else:
						# Text file
						with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
							content = f.read()

				# Check if content fits in budget
				if len(content) <= max_chars:
					memory = f'Read {source_name} ({len(content):,} chars) for goal: {goal[:50]}'
					logger.info(f'📄 {memory}')
					return ActionResult(
						extracted_content=f'Content from {source_name} ({len(content):,} chars):\n\n{content}',
						long_term_memory=memory,
						include_extracted_content_only_once=True,
					)

				# Content too large - use intelligent extraction
				logger.info(f'Content has {len(content):,} chars, using intelligent extraction')

				# Extract search terms from goal
				search_terms = await extract_search_terms(goal, context)

				# Search for each term and score chunks
				chunks = chunk_content(content, chunk_size=2000)
				chunk_scores: dict[int, int] = {}  # chunk index -> relevance score

				for term in search_terms:
					matches = search_text(content, term)
					for match in matches:
						# Find which chunk this match belongs to
						for i, chunk in enumerate(chunks):
							if chunk['start'] <= match['position'] < chunk['end']:
								chunk_scores[i] = chunk_scores.get(i, 0) + 1
								break

				if not chunk_scores:
					# No matches - return first max_chars
					truncated = content[:max_chars]
					memory = f'Read {source_name} (truncated to {max_chars:,} chars, no matches for search terms)'
					logger.info(f'📄 {memory}')
					return ActionResult(
						extracted_content=f'Content from {source_name} (first {max_chars:,} of {len(content):,} chars):\n\n{truncated}',
						long_term_memory=memory,
						include_extracted_content_only_once=True,
					)

				# Sort chunks by relevance and collect most relevant ones
				sorted_chunks = sorted(chunk_scores.items(), key=lambda x: -x[1])

				# Always include first chunk for context
				selected_indices = {0}  # Start with first chunk
				for chunk_idx, _ in sorted_chunks:
					selected_indices.add(chunk_idx)

				# Build result from selected chunks in order
				result_parts = []
				total_chars = 0
				for i in sorted(selected_indices):
					chunk = chunks[i]
					if total_chars + len(chunk['text']) > max_chars:
						break
					if i > 0 and (i - 1) not in selected_indices:
						result_parts.append('\n[...]\n')  # Indicate gap
					result_parts.append(chunk['text'])
					total_chars += len(chunk['text'])

				result_content = ''.join(result_parts)
				memory = f'Read {source_name} ({len(selected_indices)} relevant sections of {len(chunks)}) for goal: {goal[:50]}'
				logger.info(f'📄 {memory}')

				return ActionResult(
					extracted_content=f'Content from {source_name} (relevant sections, {total_chars:,} of {len(content):,} chars):\n\n{result_content}',
					long_term_memory=memory,
					include_extracted_content_only_once=True,
				)

			except Exception as e:
				error_msg = f'Error reading content: {str(e)}'
				logger.error(error_msg)
				return ActionResult(extracted_content=error_msg, long_term_memory=error_msg)

		@self.registry.action(
			'Search for text or regex patterns. Use source="page" to search current webpage, or provide a file path to search files. Returns matches with surrounding context. Faster than extract for finding specific text.',
			param_model=SearchContentAction,
		)
		async def search_content(
			params: SearchContentAction,
			browser_session: BrowserSession,
			available_file_paths: list[str],
		):
			import re

			query = params.query
			source = params.source

			# Compile regex pattern
			try:
				pattern = re.compile(query, re.IGNORECASE)
			except re.error:
				pattern = re.compile(re.escape(query), re.IGNORECASE)

			def find_matches(text: str, context_chars: int = 100) -> list[dict]:
				"""Find all matches with context."""
				matches = []
				for match in pattern.finditer(text):
					start = max(0, match.start() - context_chars)
					end = min(len(text), match.end() + context_chars)
					snippet = text[start:end].replace('\n', ' ')
					matches.append({
						'position': match.start(),
						'snippet': snippet,
					})
				return matches

			if source.lower() == 'page':
				# Search current webpage
				try:
					from browser_use.dom.markdown_extractor import extract_clean_markdown

					# Clear DOM cache and wait for page to settle before extracting
					if browser_session._dom_watchdog:
						browser_session._dom_watchdog.clear_cache()

					# Wait for network to settle
					wait_time = browser_session.browser_profile.wait_for_network_idle_page_load_time
					await asyncio.sleep(wait_time)

					page_text, _ = await extract_clean_markdown(browser_session=browser_session, extract_links=False)

					if not page_text:
						return ActionResult(
							extracted_content='Error: No page content available to search',
							long_term_memory='Search failed: no page content',
						)

					matches = find_matches(page_text, context_chars=150)

					if not matches:
						result_text = f'No matches found for "{query}" on current page'
					else:
						result_parts = [f'Found {len(matches)} matches for "{query}" on current page:']
						for i, m in enumerate(matches[:20], 1):
							result_parts.append(f'  {i}. (char {m["position"]}): ...{m["snippet"]}...')
						if len(matches) > 20:
							result_parts.append(f'  ... and {len(matches) - 20} more matches')
						result_text = '\n'.join(result_parts)

					memory = f'Searched page for "{query}": {len(matches)} matches'
					logger.info(f'🔍 {memory}')
					return ActionResult(extracted_content=result_text, long_term_memory=memory)

				except Exception as e:
					error_msg = f'Error searching page: {str(e)}'
					logger.error(error_msg)
					return ActionResult(extracted_content=error_msg, long_term_memory=error_msg)

			else:
				# Search a file
				file_path = source

				if available_file_paths and file_path in available_file_paths:
					pass
				elif not os.path.isabs(file_path):
					return ActionResult(
						extracted_content=f'Error: File path must be absolute or in available_file_paths: {file_path}',
						long_term_memory=f'Failed to search: invalid path',
					)

				if not os.path.exists(file_path):
					return ActionResult(
						extracted_content=f'Error: File not found: {file_path}',
						long_term_memory=f'Failed to search: file not found',
					)

				# Determine file type and search accordingly
				ext = os.path.splitext(file_path)[1].lower()

				try:
					if ext == '.pdf':
						# Search PDF directly using pypdf
						import pypdf

						reader = pypdf.PdfReader(file_path)
						results = []

						for page_num, page in enumerate(reader.pages, 1):
							text = page.extract_text() or ''
							if not text:
								continue
							for match in pattern.finditer(text):
								start = max(0, match.start() - 150)
								end = min(len(text), match.end() + 150)
								snippet = text[start:end].replace('\n', ' ')
								results.append({'page': page_num, 'snippet': snippet})

						if not results:
							result_text = f'No matches found for "{query}" in {file_path}'
						else:
							result_parts = [f'Found {len(results)} matches for "{query}":']
							for r in results[:20]:
								result_parts.append(f'  Page {r["page"]}: ...{r["snippet"]}...')
							if len(results) > 20:
								result_parts.append(f'  ... and {len(results) - 20} more matches')
							result_text = '\n'.join(result_parts)

						memory = f'Searched file for "{query}": {len(results)} matches'

					else:
						# Text file search
						with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
							content = f.read()

						lines = content.split('\n')
						matches = []
						for line_num, line in enumerate(lines, 1):
							for match in pattern.finditer(line):
								start = max(0, match.start() - 50)
								end = min(len(line), match.end() + 50)
								matches.append({
									'line': line_num,
									'snippet': line[start:end],
								})

						if not matches:
							result_text = f'No matches found for "{query}" in {file_path}'
						else:
							result_parts = [f'Found {len(matches)} matches for "{query}" in file:']
							for m in matches[:20]:
								result_parts.append(f'  Line {m["line"]}: ...{m["snippet"]}...')
							if len(matches) > 20:
								result_parts.append(f'  ... and {len(matches) - 20} more matches')
							result_text = '\n'.join(result_parts)

						memory = f'Searched file for "{query}": {len(matches)} matches'

					logger.info(f'🔍 {memory}')
					return ActionResult(extracted_content=result_text, long_term_memory=memory)

				except Exception as e:
					error_msg = f'Error searching file: {str(e)}'
					logger.error(error_msg)
					return ActionResult(extracted_content=error_msg, long_term_memory=error_msg)

		@self.registry.action(
			"""Execute browser JavaScript. Best practice: wrap in IIFE (function(){...})() with try-catch for safety. Use ONLY browser APIs (document, window, DOM). NO Node.js APIs (fs, require, process). Example: (function(){try{const el=document.querySelector('#id');return el?el.value:'not found'}catch(e){return 'Error: '+e.message}})() Avoid comments. Use for hover, drag, zoom, custom selectors, extract/filter links, or analysing page structure. IMPORTANT: Shadow DOM elements with [index] markers can be clicked directly with click(index) — do NOT use evaluate() to click them. Only use evaluate for shadow DOM elements that are NOT indexed. Limit output size.""",
			param_model=EvaluateAction,
			terminates_sequence=True,
		)
		async def evaluate(params: EvaluateAction, browser_session: BrowserSession):
			return await execute_evaluate_action(params, browser_session)

	def _register_done_action(self, output_model: type[T] | None, display_files_in_done_text: bool = True):
		if output_model is not None:
			self.display_files_in_done_text = display_files_in_done_text

			@self.registry.action(
				'Complete task with structured output.',
				param_model=StructuredOutputAction[output_model],
			)
			async def done(params: StructuredOutputAction, file_system: FileSystem, browser_session: BrowserSession):
				return self.build_done_result(params, file_system=file_system, browser_session=browser_session)

		else:

			@self.registry.action(
				'Complete task. Only report actions you performed and data you extracted in this session.',
				param_model=DoneAction,
			)
			async def done(params: DoneAction, file_system: FileSystem):
				return self.build_done_result(params, file_system=file_system)

	def build_done_result(
		self,
		params: DoneAction | StructuredDoneInput[Any],
		*,
		file_system: FileSystem,
		browser_session: BrowserSession | None = None,
	) -> ActionResult:
		"""Build the terminal result for legacy and native done paths."""
		return build_done_action_result(
			params,
			file_system=file_system,
			browser_session=browser_session,
			display_files_in_done_text=self.display_files_in_done_text,
		)

	def use_structured_output_action(self, output_model: type[T]):
		self._output_model = output_model
		self._register_done_action(output_model)

	def get_output_model(self) -> type[BaseModel] | None:
		"""Get the output model if structured output is configured."""
		return self._output_model

	# Register ---------------------------------------------------------------

	def action(self, description: str, **kwargs):
		"""Decorator for registering custom actions

		@param description: Describe the LLM what the function does (better description == better function calling)
		"""
		return self.registry.action(description, **kwargs)

	def exclude_action(self, action_name: str) -> None:
		"""Exclude an action from the tools registry.

		This method can be used to remove actions after initialization,
		useful for enforcing constraints like disabling screenshot when use_vision != 'auto'.

		Args:
			action_name: Name of the action to exclude (e.g., 'screenshot')
		"""
		self.registry.exclude_action(action_name)

	def _register_click_action(self) -> None:
		"""Register the click action with or without coordinate support based on current setting."""
		# Remove existing click action if present
		if 'click' in self.registry.registry.actions:
			del self.registry.registry.actions['click']

		if self._coordinate_clicking_enabled:
			# Register click action WITH coordinate support
			@self.registry.action(
				'Click element by index or coordinates. Use coordinates only if the index is not available. Either provide coordinates or index.',
				param_model=ClickElementAction,
			)
			async def click(params: ClickElementAction, browser_session: BrowserSession):
				# Validate that either index or coordinates are provided
				if params.index is None and (params.coordinate_x is None or params.coordinate_y is None):
					return ActionResult(error='Must provide either index or both coordinate_x and coordinate_y')

				# Try index-based clicking first if index is provided
				if params.index is not None:
					return await click_by_index_action(params, browser_session)
				# Coordinate-based clicking when index is not provided
				else:
					return await click_by_coordinate_action(params, browser_session)
		else:
			# Register click action WITHOUT coordinate support (index only)
			@self.registry.action(
				'Click element by index.',
				param_model=ClickElementActionIndexOnly,
			)
			async def click(params: ClickElementActionIndexOnly, browser_session: BrowserSession):
				return await click_by_index_action(params, browser_session)

	def set_coordinate_clicking(self, enabled: bool) -> None:
		"""Enable or disable coordinate-based clicking.

		When enabled, the click action accepts both index and coordinate parameters.
		When disabled (default), only index-based clicking is available.

		This is automatically enabled for models that support coordinate clicking:
		- claude-sonnet-4-5
		- claude-opus-4-5
		- claude-fable-5
		- gemini-3-pro
		- browser-use/* models

		Args:
			enabled: True to enable coordinate clicking, False to disable
		"""
		if enabled == self._coordinate_clicking_enabled:
			return  # No change needed

		self._coordinate_clicking_enabled = enabled
		self._register_click_action()
		logger.debug(f'Coordinate clicking {"enabled" if enabled else "disabled"}')


# Alias for backwards compatibility
Controller = Tools
