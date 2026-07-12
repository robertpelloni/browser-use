import asyncio
import importlib.metadata
import json
import io
import logging
import random
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar, cast, overload

from google import genai
from google.auth.credentials import Credentials
from google.genai import types
from google.genai.types import MediaModality
from pydantic import BaseModel

from browser_use.llm.base import BaseChatModel, exponential_backoff_retry
from browser_use.llm.exceptions import ModelProviderError
from browser_use.llm.google.serializer import GoogleMessageSerializer
from browser_use.llm.messages import BaseMessage, Function, ToolCall
from browser_use.llm.schema import SchemaOptimizer
from browser_use.llm.views import ChatInvokeCompletion, ChatInvokeUsage

T = TypeVar('T', bound=BaseModel)


VerifiedGeminiModels = Literal[
	'gemini-2.0-flash',
	'gemini-2.0-flash-exp',
	'gemini-2.0-flash-lite-preview-02-05',
	'Gemini-2.0-exp',
	'gemini-2.5-flash',
	'gemini-2.5-flash-lite',
	'gemini-flash-lite-latest',
	'gemini-2.5-pro',
	'gemini-3-pro-preview',
	'gemini-3.1-pro-preview',
	'gemini-3-flash-preview',
	'gemini-3.1-flash-lite',
	'gemma-3-27b-it',
	'gemma-3-4b',
	'gemma-3-12b',
	'gemma-3n-e2b',
	'gemma-3n-e4b',
]


@dataclass
class ChatGoogle(BaseChatModel):
	"""
	A wrapper around Google's Gemini chat model using the genai client.

	This class accepts all genai.Client parameters while adding model,
	temperature, and config parameters for the LLM interface.

	Args:
		model: The Gemini model to use
		temperature: Temperature for response generation
		config: Additional configuration parameters to pass to generate_content
			(e.g., tools, safety_settings, etc.). Tools defined here can be cached.
		api_key: Google API key
		vertexai: Whether to use Vertex AI
		credentials: Google credentials object
		project: Google Cloud project ID
		location: Google Cloud location
		http_options: HTTP options for the client
		include_system_in_user: If True, system messages are included in the first user message
		supports_structured_output: If True, uses native JSON mode; if False, uses prompt-based fallback
		max_retries: Number of retries for retryable errors (default: 5)
		retryable_status_codes: List of HTTP status codes to retry on (default: [429, 500, 502, 503, 504])
		retry_base_delay: Base delay in seconds for exponential backoff (default: 1.0)
		retry_max_delay: Maximum delay in seconds between retries (default: 60.0)

	Context Caching:
		Gemini 2.5 models automatically use implicit caching for repeated prefixes (min 1024 tokens).
		Enable explicit caching with use_cache=True to cache system instructions and tools,
		reducing costs by ~90% for cached content. Explicit caching is useful when:
		- You have long system instructions (>1024 tokens)
		- You want guaranteed caching across sessions
		- You're using tools that should be cached

	Examples:
		# Basic usage (implicit caching automatic on 2.5 models)
		llm = ChatGoogle(model='gemini-2.0-flash-exp')

		# With tools (can be cached)
		from google.genai import types
		llm = ChatGoogle(
			model='gemini-2.0-flash-exp',
			config={
				'tools': [types.Tool(code_execution=types.ToolCodeExecution())]
			},
			max_retries=5,
			retryable_status_codes=[429, 500, 502, 503, 504],
			retry_base_delay=1.0,
			retry_max_delay=60.0,
		)

		# Enable explicit caching for system instructions + tools
		llm = ChatGoogle(
			model='gemini-2.0-flash-exp',
			use_cache=True,
			cache_ttl='3600s',  # 1 hour
			config={'tools': [...]}
		)
	"""

	# Model configuration
	model: VerifiedGeminiModels | str
	supports_native_tool_calling: bool = True
	supports_parallel_tool_calls: bool = True
	temperature: float | None = None
	top_p: float | None = None
	seed: int | None = None
	thinking_budget: int | None = None  # for Gemini 2.5: -1 for dynamic (default), 0 disables, or token count
	thinking_level: Literal['minimal', 'low', 'medium', 'high'] | None = (
		None  # for Gemini 3: Pro supports low/high, Flash supports all levels
	)
	max_output_tokens: int | None = 8096
	config: types.GenerateContentConfigDict | None = None
	include_system_in_user: bool = False
	supports_structured_output: bool = True  # New flag
	max_retries: int = 5  # Number of retries for retryable errors
	retryable_status_codes: list[int] = field(default_factory=lambda: [429, 500, 502, 503, 504])  # Status codes to retry on
	retry_base_delay: float = 1.0  # Base delay in seconds for exponential backoff
	retry_max_delay: float = 60.0  # Maximum delay in seconds between retries

	# Client initialization parameters
	api_key: str | None = None
	vertexai: bool | None = None
	credentials: Credentials | None = None
	project: str | None = None
	location: str | None = None
	http_options: types.HttpOptions | types.HttpOptionsDict | None = None

	# Caching configuration
	use_cache: bool = True  # Enable explicit context caching (default: True for cost savings)
	cache_ttl: str = '300s'  # Cache time-to-live (default 5min)
	cache_name: str | None = None  # Reuse existing cache by name

	# Internal client cache to prevent connection issues
	_client: genai.Client | None = None
	_context_cache: types.CachedContent | None = None  # Explicit context cache

	# Static
	@property
	def provider(self) -> str:
		return 'google'

	@property
	def logger(self) -> logging.Logger:
		"""Get logger for this chat instance"""
		return logging.getLogger(f'browser_use.llm.google.{self.model}')

	def _get_http_options(self) -> dict[str, Any]:
		"""Get http options with the default headers set."""
		try:
			bu_version = importlib.metadata.version('browser-use')
		except importlib.metadata.PackageNotFoundError:
			bu_version = 'unknown'

		header_value = f'browser-use/{bu_version}'

		http_opts: dict[str, Any] = {}

		if self.http_options is not None:
			if isinstance(self.http_options, types.HttpOptions):
				http_opts = self.http_options.model_dump(exclude_unset=True)
			elif isinstance(self.http_options, dict):
				http_opts = dict(self.http_options)

		headers: dict[str, str] = {}
		existing_headers = http_opts.get('headers')
		if isinstance(existing_headers, dict):
			headers = {str(k): str(v) for k, v in existing_headers.items()}

		headers['x-goog-api-client'] = header_value
		http_opts['headers'] = headers

		return http_opts

	def _get_client_params(self) -> dict[str, Any]:
		"""Prepare client parameters dictionary."""
		# Define base client params
		base_params = {
			'api_key': self.api_key,
			'vertexai': self.vertexai,
			'credentials': self.credentials,
			'project': self.project,
			'location': self.location,
			'http_options': self._get_http_options(),
		}

		# Create client_params dict with non-None values
		client_params = {k: v for k, v in base_params.items() if v is not None}

		return client_params

	def get_client(self) -> genai.Client:
		"""
		Returns a genai.Client instance.

		Returns:
			genai.Client: An instance of the Google genai client.
		"""
		if self._client is not None:
			return self._client

		client_params = self._get_client_params()
		self._client = genai.Client(**client_params)
		return self._client

	@property
	def name(self) -> str:
		return str(self.model)

	def __repr__(self) -> str:
		"""Safe repr that doesn't expose API keys"""
		from browser_use.llm.sanitization import sanitize_api_key
		return f'ChatGoogle(model={self.model!r}, api_key={sanitize_api_key(self.api_key)!r})'

	def __str__(self) -> str:
		"""Safe str that doesn't expose API keys"""
		from browser_use.llm.sanitization import sanitize_api_key
		return f'ChatGoogle(model={self.model}, api_key={sanitize_api_key(self.api_key)})'

	def _get_stop_reason(self, response: types.GenerateContentResponse) -> str | None:
		"""Extract stop_reason from Google response."""
		if hasattr(response, 'candidates') and response.candidates:
			return str(response.candidates[0].finish_reason) if hasattr(response.candidates[0], 'finish_reason') else None
		return None

	def _get_usage(self, response: types.GenerateContentResponse) -> ChatInvokeUsage | None:
		usage: ChatInvokeUsage | None = None

		if response.usage_metadata is not None:
			image_tokens = 0
			if response.usage_metadata.prompt_tokens_details is not None:
				image_tokens = sum(
					detail.token_count or 0
					for detail in response.usage_metadata.prompt_tokens_details
					if detail.modality == MediaModality.IMAGE
				)

			usage = ChatInvokeUsage(
				prompt_tokens=response.usage_metadata.prompt_token_count or 0,
				completion_tokens=(response.usage_metadata.candidates_token_count or 0)
				+ (response.usage_metadata.thoughts_token_count or 0),
				total_tokens=response.usage_metadata.total_token_count or 0,
				prompt_cached_tokens=response.usage_metadata.cached_content_token_count,
				prompt_cache_creation_tokens=None,
				prompt_image_tokens=image_tokens,
			)
		else:
			# Log when usage metadata is missing to help identify edge cases
			self.logger.warning(
				f'⚠️  No usage_metadata in response from {self.model}. '
				f'Usage tracking will be skipped for this request. '
				f'This may occur with certain API errors or rate limits.'
			)

		return usage

	async def astream(self, messages: list[BaseMessage], output_format: type[T]):
		"""
		Streaming method that returns tasks for actions and complete response.
		Returns (actions_task, complete_task) for true parallel execution.
		"""
		import time

		astream_start = time.time()
		print('[TIMING] astream: START at 0.000s')
		contents, system_instruction = GoogleMessageSerializer.serialize_messages(
			messages, include_system_in_user=self.include_system_in_user
		)

		# Build config dictionary starting with user-provided config
		config: types.GenerateContentConfigDict = {}
		if self.config:
			config = self.config.copy()

		# Apply model-specific configuration
		if self.temperature is not None:
			config['temperature'] = self.temperature

		# Add system instruction if present
		if system_instruction:
			config['system_instruction'] = system_instruction

		if self.top_p is not None:
			config['top_p'] = self.top_p

		if self.seed is not None:
			config['seed'] = self.seed

		# Set default for flash models
		if self.thinking_budget is None and ('gemini-2.5-flash' in self.model or 'gemini-flash' in self.model):
			self.thinking_budget = 0
			print(f'[TIMING] astream: Auto-set thinking_budget=0 for flash model')

		if self.thinking_budget is not None:
			thinking_config_dict: types.ThinkingConfigDict = {'thinking_budget': self.thinking_budget}
			config['thinking_config'] = thinking_config_dict
			print(f'[TIMING] astream: Applied thinking_budget={self.thinking_budget} to config')

		if self.max_output_tokens is not None:
			config['max_output_tokens'] = self.max_output_tokens

		# Handle structured output
		config['response_mime_type'] = 'application/json'
		optimized_schema = SchemaOptimizer.create_optimized_json_schema(output_format)
		gemini_schema = self._fix_gemini_schema(optimized_schema)
		config['response_schema'] = gemini_schema

		# Create streaming request - must await to get the async iterable
		stream_create_start = time.time()
		print(f'[TIMING] astream: Calling generate_content_stream at {stream_create_start - astream_start:.3f}s')
		stream = await self.get_client().aio.models.generate_content_stream(
			model=self.model,
			contents=contents,
			config=config,
		)
		stream_create_time = time.time() - stream_create_start
		print(f'[TIMING] astream: Stream created in {stream_create_time:.3f}s')

		# Shared state for coordination
		shared_state = {
			'full_response_text': '',
			'stripped_response': '',
			'actions_completion': None,
			'complete_completion': None,
			'last_chunk': None,
			'actions_ready': asyncio.Event(),
			'complete_ready': asyncio.Event(),
			'first_chunk_ready': asyncio.Event(),
			'error': None,
			'stream_processor_task': None,
		}

		async def stream_processor():
			"""Process the stream and populate shared state"""
			processor_start = time.time()
			print(f'[TIMING] stream_processor: START at {processor_start - astream_start:.3f}s')
			chunk_count = 0

			try:
				async for chunk in stream:
					chunk_count += 1
					chunk_time = time.time() - processor_start

					# Signal that first chunk arrived
					if not shared_state['first_chunk_ready'].is_set():
						print(
							f'[TIMING] stream_processor: First chunk at {chunk_time:.3f}s (chunk #{chunk_count}) chunck {chunk.text}'
						)
						shared_state['first_chunk_ready'].set()

					if chunk.text:
						chunk_text_len = len(chunk.text)
						print(f'[TIMING] stream_processor: Chunk #{chunk_count} received {chunk_text_len} chars at {chunk_time:.3f}s: {repr(chunk.text[:100])}')
						shared_state['full_response_text'] += chunk.text
						shared_state['stripped_response'] += chunk.text.strip().replace('\n', '').replace(' ', '')

						# Check for actions - simplified: just count [ and ] after "action":[
						if shared_state['actions_completion'] is None:
							stripped = shared_state['stripped_response']

							# Look for "action":[ to find start of action array
							if '"action":[' in stripped:
								# Count all [ and ] in the entire response
								open_brackets = stripped.count('[')
								close_brackets = stripped.count(']')

								print(
									f'[TIMING] stream_processor: Chunk #{chunk_count} - brackets: [ {open_brackets} ] {close_brackets}'
								)

								# If brackets match, we have complete action array
								if open_brackets == close_brackets and close_brackets > 0:
									# Find the last ] position
									last_bracket_pos = stripped.rfind(']')

									# Extract everything up to and including the last ]
									partial_json = stripped[: last_bracket_pos + 1] + '}'

									print(
										f'[TIMING] stream_processor: Attempting to parse at {chunk_time:.3f}s (chunk #{chunk_count})'
									)
									print(f'[TIMING] stream_processor: JSON snippet: {partial_json[:200]}...')

									try:
										# Parse and validate actions
										actions_data = json.loads(partial_json)
										actions_completion = output_format.model_validate(actions_data)

										shared_state['actions_completion'] = ChatInvokeCompletion(
											completion=actions_completion,
											usage=ChatInvokeUsage(
												prompt_tokens=0,
												completion_tokens=0,
												total_tokens=0,
												prompt_cached_tokens=None,
												prompt_cache_creation_tokens=None,
												prompt_image_tokens=None,
											),
										)
										actions_ready_time = time.time() - processor_start
										print(
											f'[TIMING] stream_processor: ✅ ACTIONS READY at {actions_ready_time:.3f}s (chunk #{chunk_count})'
										)
										shared_state['actions_ready'].set()
									except Exception as e:
										# Not ready yet, continue streaming
										print(
											f'[TIMING] stream_processor: ❌ Parse failed at {chunk_time:.3f}s: {type(e).__name__}'
										)

					shared_state['last_chunk'] = chunk
					# Yield control to allow other tasks to run
					await asyncio.sleep(0)

				# Process final complete response
				if shared_state['full_response_text']:
					try:
						text = shared_state['full_response_text'].strip()
						if text.startswith('```json') and text.endswith('```'):
							text = text[7:-3].strip()
						elif text.startswith('```') and text.endswith('```'):
							text = text[3:-3].strip()

						parsed_data = json.loads(text)
						completion = output_format.model_validate(parsed_data)

						usage = (
							self._get_usage(shared_state['last_chunk'])
							if shared_state['last_chunk']
							else ChatInvokeUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0)
						)

						shared_state['complete_completion'] = ChatInvokeCompletion(completion=completion, usage=usage)

						# If actions were never parsed during streaming, use the complete response
						if shared_state['actions_completion'] is None:
							shared_state['actions_completion'] = ChatInvokeCompletion(completion=completion, usage=usage)
							shared_state['actions_ready'].set()

						shared_state['complete_ready'].set()
					except (json.JSONDecodeError, ValueError) as e:
						shared_state['error'] = ModelProviderError(
							message=f'Failed to parse final response: {str(e)}',
							status_code=500,
							model=self.model,
						)
						shared_state['complete_ready'].set()
			except Exception as e:
				shared_state['error'] = e
				shared_state['actions_ready'].set()
				shared_state['complete_ready'].set()

		async def get_actions():
			"""Task that waits for and returns actions"""
			get_actions_start = time.time()
			print(f'[TIMING] get_actions: START waiting at {get_actions_start - astream_start:.3f}s')

			# Ensure stream processor stays alive
			task = shared_state['stream_processor_task']
			if task and task.done():
				# If processor finished early, check for errors
				try:
					await task
				except Exception as e:
					raise e

			await shared_state['actions_ready'].wait()
			wait_time = time.time() - get_actions_start
			total_time = time.time() - astream_start
			print(f'[TIMING] get_actions: ✅ ACTIONS RECEIVED after {wait_time:.3f}s wait (total: {total_time:.3f}s)')

			if shared_state['error']:
				raise shared_state['error']
			return shared_state['actions_completion']

		async def get_complete():
			"""Task that waits for and returns complete response"""
			await shared_state['complete_ready'].wait()
			if shared_state['error']:
				raise shared_state['error']

			# Ensure stream processor completes
			task = shared_state['stream_processor_task']
			if task:
				try:
					await task
				except Exception as e:
					if not shared_state['error']:
						raise e

			return shared_state['complete_completion']

		# Start the stream processor and store the task
		task_create_time = time.time()
		print(f'[TIMING] astream: Creating stream processor task at {task_create_time - astream_start:.3f}s')
		shared_state['stream_processor_task'] = asyncio.create_task(stream_processor())

		# Wait for first chunk to arrive before returning
		# This ensures the stream is actually started and we can detect errors early
		print('[TIMING] astream: Waiting for first chunk...')
		await shared_state['first_chunk_ready'].wait()

		return_time = time.time() - astream_start
		print(f'[TIMING] astream: ✅ RETURNING tasks at {return_time:.3f}s')

		# Return the two coroutines - they will complete as soon as their respective events are set
		return get_actions(), get_complete()

	async def astream_parallel_tasks(self, messages: list[BaseMessage], output_format: type[T]) -> tuple[asyncio.Task, asyncio.Task]:
		"""
		Create two parallel tasks: one for actions, one for complete response.
		Returns a tuple of (actions_task, complete_response_task).
		"""
		contents, system_instruction = GoogleMessageSerializer.serialize_messages(
			messages, include_system_in_user=self.include_system_in_user
		)

		# Build config dictionary starting with user-provided config
		config: types.GenerateContentConfigDict = {}
		if self.config:
			config = self.config.copy()

		# Apply model-specific configuration
		if self.temperature is not None:
			config['temperature'] = self.temperature

		# Add system instruction if present
		if system_instruction:
			config['system_instruction'] = system_instruction

		if self.top_p is not None:
			config['top_p'] = self.top_p

		if self.seed is not None:
			config['seed'] = self.seed

		# Set default for flash models
		if self.thinking_budget is None and ('gemini-2.5-flash' in self.model or 'gemini-flash' in self.model):
			self.thinking_budget = 0

		if self.thinking_budget is not None:
			thinking_config_dict: types.ThinkingConfigDict = {'thinking_budget': self.thinking_budget}
			config['thinking_config'] = thinking_config_dict

		if self.max_output_tokens is not None:
			config['max_output_tokens'] = self.max_output_tokens

		# Handle structured output
		config['response_mime_type'] = 'application/json'
		optimized_schema = SchemaOptimizer.create_optimized_json_schema(output_format)
		gemini_schema = self._fix_gemini_schema(optimized_schema)
		config['response_schema'] = gemini_schema

		# Shared state for coordination between tasks
		actions_completion = None
		complete_response_completion = None
		stream_done = asyncio.Event()

		async def _actions_task() -> ChatInvokeCompletion[T] | None:
			"""Task that extracts and returns actions as soon as they're available."""
			nonlocal actions_completion
			
			# Create streaming request
			stream = await self.get_client().aio.models.generate_content_stream(
				model=self.model,
				contents=contents,
				config=config,
			)

			stripped_response = ""
			
			async for chunk in stream:
				if chunk.text:
					stripped_response += chunk.text.strip().replace("\n", "").replace(" ", "")

					# Extract actions as soon as we detect them
					if "],\"thinking\":" in stripped_response:
						end_index = stripped_response.index("\"thinking\":")
						actions_json = stripped_response[:end_index]
						actions_json = actions_json.replace("{\"action\":", "")

						try:
							# Parse and validate actions
							actions_data = json.loads("{\"action\":" + actions_json + "]}")
							actions_completion = ChatInvokeCompletion(
								completion=output_format.model_validate(actions_data),
								usage=ChatInvokeUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0)
							)
							return actions_completion
						except (json.JSONDecodeError, ValueError) as e:
							pass  # Continue if we can't parse actions yet

			# If we get here, no actions were found
			return None

		async def _complete_response_task() -> ChatInvokeCompletion[T]:
			"""Task that waits for the complete response."""
			nonlocal complete_response_completion
			
			# Create streaming request
			stream = await self.get_client().aio.models.generate_content_stream(
				model=self.model,
				contents=contents,
				config=config,
			)

			full_response_text = ""
			last_chunk = None

			async for chunk in stream:
				if chunk.text:
					full_response_text += chunk.text
				last_chunk = chunk

			# Calculate final usage from last chunk
			usage = self._get_usage(last_chunk) if last_chunk else ChatInvokeUsage(
				prompt_tokens=0, completion_tokens=0, total_tokens=0
			)

			# Parse final complete response
			if full_response_text:
				try:
					text = full_response_text.strip()
					if text.startswith('```json') and text.endswith('```'):
						text = text[7:-3].strip()
					elif text.startswith('```') and text.endswith('```'):
						text = text[3:-3].strip()

					parsed_data = json.loads(text)
					complete_response_completion = ChatInvokeCompletion(
						completion=output_format.model_validate(parsed_data),
						usage=usage
					)
					return complete_response_completion
				except (json.JSONDecodeError, ValueError) as e:
					raise ModelProviderError(
						message=f'Failed to parse final response: {str(e)}',
						status_code=500,
						model=self.model,
					) from e
			else:
				raise ModelProviderError(
					message='No response received from model',
					status_code=500,
					model=self.model,
				)

		# Create and return both tasks
		actions_task = asyncio.create_task(_actions_task())
		complete_response_task = asyncio.create_task(_complete_response_task())
		
		return actions_task, complete_response_task

	@overload
	async def ainvoke(
		self, messages: list[BaseMessage], output_format: None = None, **kwargs: Any
	) -> ChatInvokeCompletion[str]: ...

	@overload
	async def ainvoke(self, messages: list[BaseMessage], output_format: type[T], **kwargs: Any) -> ChatInvokeCompletion[T]: ...


	async def astream_parallel(self, messages: list[BaseMessage], output_format: type[T]):
		"""
		Streaming method that yields actions first, then full response for true parallel execution.
		"""
		contents, system_instruction = GoogleMessageSerializer.serialize_messages(
			messages, include_system_in_user=self.include_system_in_user
		)

		# Build config dictionary starting with user-provided config
		config: types.GenerateContentConfigDict = {}
		if self.config:
			config = self.config.copy()

		# Apply model-specific configuration
		if self.temperature is not None:
			config['temperature'] = self.temperature

		# Add system instruction if present
		if system_instruction:
			config['system_instruction'] = system_instruction

		if self.top_p is not None:
			config['top_p'] = self.top_p

		if self.seed is not None:
			config['seed'] = self.seed

		# Set default for flash models
		if self.thinking_budget is None and ('gemini-2.5-flash' in self.model or 'gemini-flash' in self.model):
			self.thinking_budget = 0

		if self.thinking_budget is not None:
			thinking_config_dict: types.ThinkingConfigDict = {'thinking_budget': self.thinking_budget}
			config['thinking_config'] = thinking_config_dict

		if self.max_output_tokens is not None:
			config['max_output_tokens'] = self.max_output_tokens

		# Handle structured output
		config['response_mime_type'] = 'application/json'
		optimized_schema = SchemaOptimizer.create_optimized_json_schema(output_format)
		gemini_schema = self._fix_gemini_schema(optimized_schema)
		config['response_schema'] = gemini_schema

		# Create streaming request
		stream = await self.get_client().aio.models.generate_content_stream(
			model=self.model,
			contents=contents,
			config=config,
		)

		# Track streaming state
		full_response_text = ""
		stripped_response = ""
		actions_yielded = False
		last_chunk = None

		async for chunk in stream:
			if chunk.text:
				full_response_text += chunk.text
				stripped_response += chunk.text.strip().replace("\n", "").replace(" ", "")

				# Yield actions as soon as we detect them
				if not actions_yielded and "],\"thinking\":" in stripped_response:
					end_index = stripped_response.index("\"thinking\":")
					actions_json = stripped_response[:end_index]
					actions_json = actions_json.replace("{\"action\":", "")

					try:
						# Parse and validate actions
						actions_data = json.loads("{\"action\":" + actions_json + "]}")
						actions_completion = output_format.model_validate(actions_data)

						yield ChatInvokeCompletion(
							completion=actions_completion,
							usage=ChatInvokeUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0)
						)
						actions_yielded = True
					except (json.JSONDecodeError, ValueError) as e:
						pass  # Continue if we can't parse actions yet

			last_chunk = chunk

		# Calculate final usage from last chunk
		usage = self._get_usage(last_chunk) if last_chunk else ChatInvokeUsage(
			prompt_tokens=0, completion_tokens=0, total_tokens=0
		)

		# Yield final complete response
		if full_response_text:
			try:
				text = full_response_text.strip()
				if text.startswith('```json') and text.endswith('```'):
					text = text[7:-3].strip()
				elif text.startswith('```') and text.endswith('```'):
					text = text[3:-3].strip()

				parsed_data = json.loads(text)
				completion = output_format.model_validate(parsed_data)

				yield ChatInvokeCompletion(
					completion=completion,
					usage=usage
				)
			except (json.JSONDecodeError, ValueError) as e:
				raise ModelProviderError(
					message=f'Failed to parse final response: {str(e)}',
					status_code=500,
					model=self.model,
				) from e

	async def astream(self, messages: list[BaseMessage], output_format: type[T] | None = None) -> ChatInvokeCompletion[T] | ChatInvokeCompletion[str]:
		"""
		Invoke the model using streaming API and produce a response equivalent to the non-streaming one.

		Args:
			messages: List of chat messages
			output_format: Optional Pydantic model class for structured output

		Returns:
			Either a string response or an instance of output_format wrapped in ChatInvokeCompletion
		"""
		contents, system_instruction = GoogleMessageSerializer.serialize_messages(
			messages, include_system_in_user=self.include_system_in_user
		)

		# Build config dictionary starting with user-provided config
		config: types.GenerateContentConfigDict = {}
		if self.config:
			config = self.config.copy()

		# Apply model-specific configuration
		if self.temperature is not None:
			config['temperature'] = self.temperature

		# Add system instruction if present
		if system_instruction:
			config['system_instruction'] = system_instruction

		if self.top_p is not None:
			config['top_p'] = self.top_p

		if self.seed is not None:
			config['seed'] = self.seed

		# Set default for flash models
		if self.thinking_budget is None and ('gemini-2.5-flash' in self.model or 'gemini-flash' in self.model):
			self.thinking_budget = 0

		if self.thinking_budget is not None:
			thinking_config_dict: types.ThinkingConfigDict = {'thinking_budget': self.thinking_budget}
			config['thinking_config'] = thinking_config_dict

		if self.max_output_tokens is not None:
			config['max_output_tokens'] = self.max_output_tokens

		# Handle structured output
		if output_format is not None:
			config['response_mime_type'] = 'application/json'
			# Convert Pydantic model to Gemini-compatible schema
			optimized_schema = SchemaOptimizer.create_optimized_json_schema(output_format)
			gemini_schema = self._fix_gemini_schema(optimized_schema)
			config['response_schema'] = gemini_schema

		# Create streaming request
		stream = await self.get_client().aio.models.generate_content_stream(
			model=self.model,
			contents=contents,
			config=config,
		)

		# Accumulate response text and track the last chunk for metadata
		full_response_text = ""
		stripped_response = ""
		actions = None
		last_chunk = None
		prompt_tokens = 0
		completion_tokens = 0
		total_tokens = 0
		prompt_cached_tokens = 0
		prompt_cache_creation_tokens = 0
		prompt_image_tokens = 0

		async for chunk in stream:
			if chunk.text:
				full_response_text += chunk.text
				stripped_response += chunk.text.strip().replace("\n", "").replace(" ", "")

				if not actions and "],\"thinking\":" in stripped_response:
					end_index = stripped_response.index("\"thinking\":")
					actions = stripped_response[:end_index]
					actions = actions.replace("{\"action\":", "")
					print(f"Found actions:{actions}")

			last_chunk = chunk
			"""prompt_tokens += last_chunk.usage_metadata.prompt_token_count or 0
			completion_tokens += last_chunk.usage_metadata.candidates_token_count or 0
			total_tokens += last_chunk.usage_metadata.total_token_count or 0
			prompt_cached_tokens += last_chunk.usage_metadata.cached_content_token_count or 0
			prompt_cache_creation_tokens += last_chunk.usage_metadata.cached_content_token_count or 0
			prompt_image_tokens += last_chunk.usage_metadata.prompt_image_tokens or 0"""
		# TODO: fix this
		print(f"full response text: {full_response_text}")

		usage = ChatInvokeUsage(
			prompt_tokens=prompt_tokens,
			completion_tokens=completion_tokens,
			total_tokens=total_tokens,
			prompt_cached_tokens=prompt_cached_tokens,
			prompt_cache_creation_tokens=prompt_cache_creation_tokens,
			prompt_image_tokens=prompt_image_tokens,
		)

		# Handle response parsing
		if output_format is None:
			raise ModelProviderError(
				message='No output format provided',
				status_code=500,
				model=self.model,
			)
		else:
			if full_response_text:
				try:
					text = full_response_text.strip()
					if text.startswith('```json') and text.endswith('```'):
						text = text[7:-3].strip()
					elif text.startswith('```') and text.endswith('```'):
						text = text[3:-3].strip()

					# Parse the JSON text and validate with the Pydantic model
					parsed_data = json.loads(text)
					completion = output_format.model_validate(parsed_data)
					print(type(completion))
					print(f"completion: {completion}")

					return ChatInvokeCompletion(
						completion=completion,
						usage=usage,
					)
				except (json.JSONDecodeError, ValueError) as e:
					raise ModelProviderError(
						message=f'Failed to parse or validate streaming response: {str(e)}',
						status_code=500,
						model=self.model,
					) from e
			else:
				raise ModelProviderError(
					message='No response text received from streaming',
					status_code=500,
					model=self.model,
				)


	async def ainvoke(
		self, messages: list[BaseMessage], output_format: type[T] | None = None, **kwargs: Any
	) -> ChatInvokeCompletion[T] | ChatInvokeCompletion[str]:
		"""
		Invoke the model with the given messages.

		Args:
			messages: List of chat messages
			output_format: Optional Pydantic model class for structured output

		Returns:
			Either a string response or an instance of output_format
		"""

		# Serialize messages to Google format with the include_system_in_user flag
		contents, system_instruction = GoogleMessageSerializer.serialize_messages(
			messages, include_system_in_user=self.include_system_in_user
		)

		# Build config dictionary starting with user-provided config
		config: types.GenerateContentConfigDict = {}
		if self.config:
			config = self.config.copy()

		# Extract tools from config if present (for caching)
		tools_raw = config.get('tools') if self.config else None
		tools: list[types.Tool] | None = None
		if tools_raw and isinstance(tools_raw, list):
			# Filter to only Tool objects (not dicts or other types)
			tools = [t for t in tools_raw if isinstance(t, types.Tool)]

		# Create or get context cache if enabled
		context_cache = await self._create_or_get_cache(system_instruction, tools)

		# Apply model-specific configuration (these can override config)
		if self.temperature is not None:
			config['temperature'] = self.temperature
		else:
			config['temperature'] = 1.0 if 'gemini-3' in self.model else 0.5

		# If we have a cache, use it instead of system instruction
		if context_cache and context_cache.name:
			config['cached_content'] = context_cache.name
			# Remove system_instruction and tools from config since they're in the cache
			config.pop('system_instruction', None)
			config.pop('tools', None)
			self.logger.debug(f'📦 Using cached content: {context_cache.name}')
		else:
			# Add system instruction if present (no cache)
			if system_instruction:
				config['system_instruction'] = system_instruction

		if self.top_p is not None:
			config['top_p'] = self.top_p

		if self.seed is not None:
			config['seed'] = self.seed

		# Configure thinking based on model version
		# Gemini 3 Pro: uses thinking_level only
		# Gemini 3 Flash: supports both, defaults to thinking_budget=-1
		# Gemini 2.5: uses thinking_budget only
		is_gemini_3_pro = 'gemini-3-pro' in self.model or 'gemini-3.1-pro' in self.model
		is_gemini_3_flash = 'gemini-3-flash' in self.model or 'gemini-3.1-flash' in self.model

		if is_gemini_3_pro:
			# Validate: thinking_budget should not be set for Gemini 3 Pro
			if self.thinking_budget is not None:
				self.logger.warning(
					f'thinking_budget={self.thinking_budget} is deprecated for Gemini 3 Pro and may cause '
					f'suboptimal performance. Use thinking_level instead.'
				)

			# Validate: minimal/medium only supported on Flash, not Pro
			if self.thinking_level in ('minimal', 'medium'):
				self.logger.warning(
					f'thinking_level="{self.thinking_level}" is not supported for Gemini 3 Pro. '
					f'Only "low" and "high" are valid. Falling back to "low".'
				)
				self.thinking_level = 'low'

			# Default to 'low' for Gemini 3 Pro
			if self.thinking_level is None:
				self.thinking_level = 'low'

			# Map to ThinkingLevel enum (SDK accepts string values)
			level = types.ThinkingLevel(self.thinking_level.upper())
			config['thinking_config'] = types.ThinkingConfigDict(
				thinking_level=level, include_thoughts=True
			)
		elif is_gemini_3_flash:
			# Gemini 3 Flash supports both thinking_level and thinking_budget
			# If user set thinking_level, use that; otherwise default to thinking_budget=-1
			if self.thinking_level is not None:
				level = types.ThinkingLevel(self.thinking_level.upper())
				config['thinking_config'] = types.ThinkingConfigDict(
					thinking_level=level, include_thoughts=True
				)
			else:
				if self.thinking_budget is None:
					self.thinking_budget = -1
				config['thinking_config'] = types.ThinkingConfigDict(
					thinking_budget=self.thinking_budget, include_thoughts=True
				)
		else:
			# Gemini 2.5 and earlier: use thinking_budget only (no include_thoughts support)
			if self.thinking_level is not None:
				self.logger.warning(
					f'thinking_level="{self.thinking_level}" is not supported for this model. '
					f'Use thinking_budget instead (0 to disable, -1 for dynamic, or token count).'
				)
			# Default to -1 for dynamic/auto on 2.5 models
			if self.thinking_budget is None and ('gemini-2.5' in self.model or 'gemini-flash' in self.model):
				self.thinking_budget = -1
			if self.thinking_budget is not None:
				config['thinking_config'] = types.ThinkingConfigDict(thinking_budget=self.thinking_budget)

		if self.max_output_tokens is not None:
			config['max_output_tokens'] = self.max_output_tokens

		if output_format is None:
			config.update(cast(types.GenerateContentConfigDict, self._get_native_tool_params(kwargs)))

		async def _make_api_call():
			start_time = time.time()
			self.logger.debug(f'🚀 Starting API call to {self.model}')

			try:
				if output_format is None:
					# Return string response
					self.logger.debug('📄 Requesting text response')

					response = await self.get_client().aio.models.generate_content(
						model=self.model,
						contents=contents,  # type: ignore
						config=config,
					)

					elapsed = time.time() - start_time
					self.logger.debug(f'✅ Got text response in {elapsed:.2f}s')

					# Handle case where response.text might be None
					text = self._get_text_response(response)
					tool_calls = self._get_tool_calls(response)
					if not text and not tool_calls:
						self.logger.warning('⚠️ Empty text response received')

					usage = self._get_usage(response)
					thinking, thought_signature = self._extract_thinking_and_signature(response)

					return ChatInvokeCompletion(
						completion=text,
						text_parts=text_parts if text_parts else None,
						thinking=thinking,
						usage=usage,
						stop_reason=self._get_stop_reason(response),
						tool_calls=tool_calls,
					)

				else:
					# Handle structured output
					if self.supports_structured_output:
						# Use native JSON mode
						self.logger.debug(f'🔧 Requesting structured output for {output_format.__name__}')
						config['response_mime_type'] = 'application/json'
						# Convert Pydantic model to Gemini-compatible schema
						optimized_schema = SchemaOptimizer.create_gemini_optimized_schema(output_format)

						gemini_schema = self._fix_gemini_schema(optimized_schema)
						config['response_schema'] = gemini_schema

						response = await self.get_client().aio.models.generate_content(
							model=self.model,
							contents=contents,
							config=config,
						)

						elapsed = time.time() - start_time
						self.logger.debug(f'✅ Got structured response in {elapsed:.2f}s')

						usage = self._get_usage(response)
						thinking, thought_signature = self._extract_thinking_and_signature(response)

						# Extract thinking content (Gemini 3 specific)
						thinking = self._extract_thinking(response)

						# Handle case where response.parsed might be None
						if response.parsed is None:
							self.logger.debug('📝 Parsing JSON from text response')
							# When using response_schema, Gemini returns JSON as text
							if response.text:
								try:
									# Handle JSON wrapped in markdown code blocks (common Gemini behavior)
									text = response.text.strip()
									if text.startswith('```json') and text.endswith('```'):
										text = text[7:-3].strip()
										self.logger.debug('🔧 Stripped ```json``` wrapper from response')
									elif text.startswith('```') and text.endswith('```'):
										text = text[3:-3].strip()
										self.logger.debug('🔧 Stripped ``` wrapper from response')

									# Parse the JSON text and validate with the Pydantic model
									parsed_data = json.loads(text)
									return ChatInvokeCompletion(
										completion=output_format.model_validate(parsed_data),
										thinking=thinking,
										usage=usage,
										stop_reason=self._get_stop_reason(response),
									)
								except (json.JSONDecodeError, ValueError) as e:
									self.logger.warning(f'⚠️ Failed to parse JSON response: {str(e)}')
									self.logger.debug(f'Raw response text: {response.text[:200]}...')
									raise ModelProviderError(
										message=f'Failed to parse or validate response {response}: {str(e)}',
										status_code=500,
										model=self.model,
									) from e
							else:
								self.logger.error('❌ No response text received')
								raise ModelProviderError(
									message=f'No response from model {response}',
									status_code=500,
									model=self.model,
								)

						# Ensure we return the correct type
						if isinstance(response.parsed, output_format):
							return ChatInvokeCompletion(
								completion=response.parsed,
								thinking=thinking,
								usage=usage,
								stop_reason=self._get_stop_reason(response),
							)
						else:
							# If it's not the expected type, try to validate it
							return ChatInvokeCompletion(
								completion=output_format.model_validate(response.parsed),
								thinking=thinking,
								usage=usage,
								stop_reason=self._get_stop_reason(response),
							)
					else:
						# Fallback: Request JSON in the prompt for models without native JSON mode
						self.logger.debug(f'🔄 Using fallback JSON mode for {output_format.__name__}')
						# Create a copy of messages to modify
						modified_messages = [m.model_copy(deep=True) for m in messages]

						# Add JSON instruction to the last message
						if modified_messages and isinstance(modified_messages[-1].content, str):
							json_instruction = f'\n\nPlease respond with a valid JSON object that matches this schema: {SchemaOptimizer.create_optimized_json_schema(output_format)}'
							modified_messages[-1].content += json_instruction

						# Re-serialize with modified messages
						fallback_contents, fallback_system = GoogleMessageSerializer.serialize_messages(
							modified_messages, include_system_in_user=self.include_system_in_user
						)

						# Update config with fallback system instruction if present
						fallback_config = config.copy()
						if fallback_system:
							fallback_config['system_instruction'] = fallback_system

						response = await self.get_client().aio.models.generate_content(
							model=self.model,
							contents=fallback_contents,  # type: ignore
							config=fallback_config,
						)

						elapsed = time.time() - start_time
						self.logger.debug(f'✅ Got fallback response in {elapsed:.2f}s')

						usage = self._get_usage(response)
						thinking, thought_signature = self._extract_thinking_and_signature(response)

						# Extract thinking content (Gemini 3 specific)
						thinking = self._extract_thinking(response)

						# Try to extract JSON from the text response
						if response.text:
							try:
								# Try to find JSON in the response
								text = response.text.strip()

								# Common patterns: JSON wrapped in markdown code blocks
								if text.startswith('```json') and text.endswith('```'):
									text = text[7:-3].strip()
								elif text.startswith('```') and text.endswith('```'):
									text = text[3:-3].strip()

								# Parse and validate
								parsed_data = json.loads(text)
								return ChatInvokeCompletion(
									completion=output_format.model_validate(parsed_data),
									thinking=thinking,
									usage=usage,
									stop_reason=self._get_stop_reason(response),
								)
							except (json.JSONDecodeError, ValueError) as e:
								self.logger.warning(f'⚠️ Failed to parse fallback JSON: {str(e)}')
								self.logger.debug(f'Raw response text: {response.text[:200]}...')
								raise ModelProviderError(
									message=f'Model does not support JSON mode and failed to parse JSON from text response: {str(e)}',
									status_code=500,
									model=self.model,
								) from e
						else:
							self.logger.error('❌ No response text in fallback mode')
							raise ModelProviderError(
								message='No response from model',
								status_code=500,
								model=self.model,
							)
			except Exception as e:
				elapsed = time.time() - start_time
				self.logger.error(f'💥 API call failed after {elapsed:.2f}s: {type(e).__name__}: {e}')
				# Re-raise the exception
				raise

		# Retry logic for certain errors with exponential backoff
		assert self.max_retries >= 1, 'max_retries must be at least 1'

		for attempt in range(self.max_retries):
			try:
				return await _make_api_call()
			except ModelProviderError as e:
				# Retry if status code is in retryable list and we have attempts left
				if e.status_code in self.retryable_status_codes and attempt < self.max_retries - 1:
					# Exponential backoff with jitter: base_delay * 2^attempt + random jitter
					delay = min(self.retry_base_delay * (2**attempt), self.retry_max_delay)
					jitter = random.uniform(0, delay * 0.1)  # 10% jitter
					total_delay = delay + jitter
					self.logger.warning(
						f'⚠️ Got {e.status_code} error, retrying in {total_delay:.1f}s... (attempt {attempt + 1}/{self.max_retries})'
					)
					await asyncio.sleep(total_delay)
					continue
				# Otherwise raise
				raise
			except Exception as e:
				# For non-ModelProviderError, wrap and raise
				error_message = str(e)
				status_code: int | None = None

				# Try to extract status code if available
				if hasattr(e, 'response'):
					response_obj = getattr(e, 'response', None)
					if response_obj and hasattr(response_obj, 'status_code'):
						status_code = getattr(response_obj, 'status_code', None)

				# Enhanced timeout error handling
				if 'timeout' in error_message.lower() or 'cancelled' in error_message.lower():
					if isinstance(e, asyncio.CancelledError) or 'CancelledError' in str(type(e)):
						error_message = 'Gemini API request was cancelled (likely timeout). Consider: 1) Reducing input size, 2) Using a different model, 3) Checking network connectivity.'
						status_code = 504
					else:
						status_code = 408
				elif any(indicator in error_message.lower() for indicator in ['forbidden', '403']):
					status_code = 403
				elif any(
					indicator in error_message.lower()
					for indicator in ['rate limit', 'resource exhausted', 'quota exceeded', 'too many requests', '429']
				):
					status_code = 429
				elif any(
					indicator in error_message.lower()
					for indicator in ['service unavailable', 'internal server error', 'bad gateway', '503', '502', '500']
				):
					status_code = 503

				raise ModelProviderError(
					message=error_message,
					status_code=status_code or 502,
					model=self.name,
				) from e

		raise RuntimeError('Retry loop completed without return or exception')

	def _fix_gemini_schema(self, schema: dict[str, Any]) -> dict[str, Any]:
		"""
		Convert a Pydantic model to a Gemini-compatible schema.

		This function removes unsupported properties like 'additionalProperties' and resolves
		$ref references that Gemini doesn't support.
		"""

		# Handle $defs and $ref resolution
		if '$defs' in schema:
			defs = schema.pop('$defs')

			def resolve_refs(obj: Any) -> Any:
				if isinstance(obj, dict):
					if '$ref' in obj:
						ref = obj.pop('$ref')
						ref_name = ref.split('/')[-1]
						if ref_name in defs:
							# Replace the reference with the actual definition
							resolved = defs[ref_name].copy()
							# Merge any additional properties from the reference
							for key, value in obj.items():
								if key != '$ref':
									resolved[key] = value
							return resolve_refs(resolved)
						return obj
					else:
						# Recursively process all dictionary values
						return {k: resolve_refs(v) for k, v in obj.items()}
				elif isinstance(obj, list):
					return [resolve_refs(item) for item in obj]
				return obj

			schema = resolve_refs(schema)

		# Remove unsupported properties
		def clean_schema(obj: Any, parent_key: str | None = None) -> Any:
			if isinstance(obj, dict):
				# Remove unsupported properties
				cleaned = {}
				for key, value in obj.items():
					# Only strip 'title' when it's a JSON Schema metadata field (not inside 'properties')
					# 'title' as a metadata field appears at schema level, not as a property name
					is_metadata_title = key == 'title' and parent_key != 'properties'
					if key not in ['additionalProperties', 'default'] and not is_metadata_title:
						cleaned_value = clean_schema(value, parent_key=key)
						# Handle empty object properties - Gemini doesn't allow empty OBJECT types
						if (
							key == 'properties'
							and isinstance(cleaned_value, dict)
							and len(cleaned_value) == 0
							and isinstance(obj.get('type', ''), str)
							and obj.get('type', '').upper() == 'OBJECT'
						):
							# Convert empty object to have at least one property
							cleaned['properties'] = {'_placeholder': {'type': 'string'}}
						else:
							cleaned[key] = cleaned_value

				# If this is an object type with empty properties, add a placeholder
				if (
					isinstance(cleaned.get('type', ''), str)
					and cleaned.get('type', '').upper() == 'OBJECT'
					and 'properties' in cleaned
					and isinstance(cleaned['properties'], dict)
					and len(cleaned['properties']) == 0
				):
					cleaned['properties'] = {'_placeholder': {'type': 'string'}}

				# If this is an object type with NO properties at all (e.g. dict[str, Any]),
				# Gemini cannot represent free-form objects — convert to string type.
				# The LLM will output JSON as a string, and field validators parse it back.
				if (
					isinstance(cleaned.get('type', ''), str)
					and cleaned.get('type', '').upper() == 'OBJECT'
					and 'properties' not in cleaned
				):
					cleaned['type'] = 'STRING'

				return cleaned
			elif isinstance(obj, list):
				return [clean_schema(item, parent_key=parent_key) for item in obj]
			return obj

		return clean_schema(schema)

	async def aclose_client(self) -> None:
		await self.get_client().aio.aclose()
