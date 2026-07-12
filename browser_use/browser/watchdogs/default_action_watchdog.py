"""Default browser action handlers using CDP."""

import asyncio
from typing import Literal

from browser_use.browser.events import (
	ClickCoordinateEvent,
	ClickElementEvent,
	GetDropdownOptionsEvent,
	GoBackEvent,
	GoForwardEvent,
	RefreshEvent,
	ScrollAtCoordinateEvent,
	ScrollEvent,
	ScrollToTextEvent,
	SelectDropdownOptionEvent,
	SendKeysEvent,
	TypeTextEvent,
	UploadFileEvent,
	WaitEvent,
)
from browser_use.browser.watchdog_base import BaseWatchdog
from browser_use.browser.connection_health import ConnectionHealthMonitor
from browser_use.dom.service import EnhancedDOMTreeNode
from browser_use.observability import observe_debug

# Import EnhancedDOMTreeNode and rebuild event models that have forward references to it
# This must be done after all imports are complete
ClickCoordinateEvent.model_rebuild()
ClickElementEvent.model_rebuild()
GetDropdownOptionsEvent.model_rebuild()
SelectDropdownOptionEvent.model_rebuild()
TypeTextEvent.model_rebuild()
ScrollEvent.model_rebuild()
UploadFileEvent.model_rebuild()


class DefaultActionWatchdog(BaseWatchdog):
	"""Handles default browser actions like click, type, and scroll using CDP."""
	
	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self._connection_health_monitor = None
	
	@property
	def connection_health_monitor(self) -> ConnectionHealthMonitor:
		"""Get or create the connection health monitor."""
		if self._connection_health_monitor is None:
			self._connection_health_monitor = ConnectionHealthMonitor(self.browser_session)
		return self._connection_health_monitor

	async def _execute_click_with_download_detection(
		self,
		click_coro,
		download_start_timeout: float = 0.5,
		download_complete_timeout: float = 30.0,
	) -> dict | None:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import ClickService

		return await ClickService(browser_session=self.browser_session)._execute_click_with_download_detection(
			click_coro,
			download_start_timeout=download_start_timeout,
			download_complete_timeout=download_complete_timeout,
		)

	def _is_print_related_element(self, element_node: EnhancedDOMTreeNode) -> bool:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import ClickService

		return ClickService(browser_session=self.browser_session)._is_print_related_element(element_node)

	async def _handle_print_button_click(self, element_node: EnhancedDOMTreeNode) -> dict | None:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import ClickService

		return await ClickService(browser_session=self.browser_session)._handle_print_button_click(element_node)

	@observe_debug(ignore_input=True, ignore_output=True, name='click_element_event')
	async def on_ClickElementEvent(self, event: ClickElementEvent) -> dict | None:
		"""Handle click request with CDP. Automatically waits for file downloads if triggered."""
		try:
			# Check if session is alive before attempting any operations
			if not self.browser_session.agent_focus_target_id:
				error_msg = 'Cannot execute click: browser session is corrupted (target_id=None). Session may have crashed.'
				self.logger.error(f'{error_msg}')
				raise BrowserError(error_msg)
			
			# Check connection health before attempting click
			health_monitor = self.connection_health_monitor
			if health_monitor.should_check_connection_before_action():
				self.logger.debug('🔍 Checking connection health before click action...')
				
				is_broken = await health_monitor.is_connection_broken()
				if is_broken:
					self.logger.warning('🚨 Connection appears broken, attempting recovery...')
					recovery_success = await health_monitor.attempt_connection_recovery()
					
					if not recovery_success:
						error_msg = 'Cannot execute click: CDP connection is broken and recovery failed'
						self.logger.error(f'❌ {error_msg}')
						raise BrowserError(error_msg)
					else:
						self.logger.info('✅ Connection recovery successful, proceeding with click')

	async def click_element(
		self,
		element_node: EnhancedDOMTreeNode,
		*,
		button: Literal['left', 'right', 'middle'] = 'left',
	) -> dict | None:
		"""Compatibility adapter for direct click calls that still reference this handler."""
		from browser_use.browser.services import ClickService

		return await ClickService(browser_session=self.browser_session).click_node(element_node, button=button)

	async def on_ClickCoordinateEvent(self, event: ClickCoordinateEvent) -> dict | None:
		"""Compatibility adapter for legacy event-based coordinate click dispatch."""
		return await self.click_coordinates(
			event.coordinate_x,
			event.coordinate_y,
			button=event.button,
			force=event.force,
		)

	async def click_coordinates(
		self,
		coordinate_x: int,
		coordinate_y: int,
		*,
		button: Literal['left', 'right', 'middle'] = 'left',
		force: bool = False,
	) -> dict | None:
		"""Compatibility adapter for direct coordinate-click calls that still reference this handler."""
		from browser_use.browser.services import ClickService

		return await ClickService(browser_session=self.browser_session).click_coordinates(
			coordinate_x,
			coordinate_y,
			button=button,
			force=force,
		)

	@observe_debug(ignore_input=True, ignore_output=True, name='click_coordinate_event')
	async def on_ClickCoordinateEvent(self, event: 'ClickCoordinateEvent') -> dict | None:
		"""Handle click at coordinates with CDP."""
		try:
			# Check if session is alive before attempting any operations
			if not self.browser_session.agent_focus_target_id:
				error_msg = 'Cannot execute click: browser session is corrupted (target_id=None). Session may have crashed.'
				self.logger.error(f'{error_msg}')
				raise BrowserError(error_msg)

			# If force=True, skip safety checks and click directly
			if event.force:
				self.logger.debug(f'Force clicking at coordinates ({event.coordinate_x}, {event.coordinate_y})')
				return await self._click_on_coordinate(event.coordinate_x, event.coordinate_y, force=True)

			# Get element at coordinates for safety checks
			element_node = await self.browser_session.get_dom_element_at_coordinates(event.coordinate_x, event.coordinate_y)
			if element_node is None:
				# No element found, click directly
				self.logger.debug(
					f'No element found at coordinates ({event.coordinate_x}, {event.coordinate_y}), proceeding with click anyway'
				)
				return await self._click_on_coordinate(event.coordinate_x, event.coordinate_y, force=False)

			# Safety check: file input
			if self.browser_session.is_file_input(element_node):
				msg = f'Cannot click at ({event.coordinate_x}, {event.coordinate_y}) - element is a file input. To upload files please use upload_file action'
				self.logger.info(f'{msg}')
				return {'validation_error': msg}

			# Safety check: select element
			tag_name = element_node.tag_name.lower() if element_node.tag_name else ''
			if tag_name == 'select':
				msg = f'Cannot click at ({event.coordinate_x}, {event.coordinate_y}) - element is a <select>. Use dropdown_options action instead.'
				self.logger.info(f'{msg}')
				return {'validation_error': msg}

			# Safety check: print-related elements
			is_print_element = self._is_print_related_element(element_node)
			if is_print_element:
				self.logger.info(
					f'🖨️ Detected print button at ({event.coordinate_x}, {event.coordinate_y}), generating PDF directly instead of opening dialog...'
				)
				click_metadata = await self._handle_print_button_click(element_node)
				if click_metadata and click_metadata.get('pdf_generated'):
					msg = f'Generated PDF: {click_metadata.get("path")}'
					self.logger.info(f'💾 {msg}')
					return click_metadata
				else:
					self.logger.warning('⚠️ PDF generation failed, falling back to regular click')

			# All safety checks passed, click at coordinates
			return await self._click_on_coordinate(event.coordinate_x, event.coordinate_y, force=False)

		except Exception:
			raise

	async def on_TypeTextEvent(self, event: TypeTextEvent) -> dict | None:
		"""Compatibility adapter for legacy event-based text entry dispatch."""
		return await self.type_text(
			event.node,
			event.text,
			clear=event.clear,
			is_sensitive=event.is_sensitive,
			sensitive_key_name=event.sensitive_key_name,
		)

	async def type_text(
		self,
		element_node: EnhancedDOMTreeNode,
		text: str,
		*,
		clear: bool = True,
		is_sensitive: bool = False,
		sensitive_key_name: str | None = None,
	) -> dict | None:
		"""Compatibility adapter for direct text-entry calls that still reference this handler."""
		from browser_use.browser.services import TypeService

		return await TypeService(browser_session=self.browser_session).type_node(
			element_node,
			text,
			clear=clear,
			is_sensitive=is_sensitive,
			sensitive_key_name=sensitive_key_name,
		)

	async def on_ScrollEvent(self, event: ScrollEvent) -> None:
		"""Compatibility adapter for legacy event-based scroll requests."""
		from browser_use.browser.services import ScrollService

		try:

			def invalidate_dom_cache() -> None:
				if self.browser_session._dom_watchdog:
					self.browser_session._dom_watchdog.clear_cache()

			# Convert direction and amount to pixels
			# Positive pixels = scroll down, negative = scroll up
			pixels = event.amount if event.direction == 'down' else -event.amount

			# Element-specific scrolling if node is provided
			if event.node is not None:
				element_node = event.node
				index_for_logging = element_node.backend_node_id or 'unknown'

				# Check if the element is an iframe
				is_iframe = element_node.tag_name and element_node.tag_name.upper() == 'IFRAME'

				# Try to scroll the element's container
				success = await self._scroll_element_container(element_node, pixels)
				if success:
					self.logger.debug(
						f'📜 Scrolled element {index_for_logging} container {event.direction} by {event.amount} pixels'
					)

					# For iframe scrolling, we need to force a full DOM refresh
					# because the iframe's content has changed position
					if is_iframe:
						self.logger.debug('🔄 Forcing DOM refresh after iframe scroll')
						# Note: We don't clear cached state here - let multi_act handle DOM change detection
						# by explicitly rebuilding and comparing when needed

						# Wait a bit for the scroll to settle and DOM to update
						await asyncio.sleep(0.2)

					invalidate_dom_cache()
					return None

		# Perform target-level scroll
		await self._scroll_with_cdp_gesture(pixels)

			# Note: We don't clear cached state here - let multi_act handle DOM change detection
			# by explicitly rebuilding and comparing when needed
			invalidate_dom_cache()

			# Log success
			self.logger.debug(f'📜 Scrolled {event.direction} by {event.amount} pixels')
			return None
		except Exception as e:
			raise

	async def on_ScrollAtCoordinateEvent(self, event: ScrollAtCoordinateEvent) -> None:
		"""Handle scroll at specific coordinates using CDP synthesizeScrollGesture."""
		# Check if we have a current target for scrolling
		if not self.browser_session.agent_focus_target_id:
			error_msg = 'No active target for scrolling'
			raise BrowserError(error_msg)

		try:
			# Get focused CDP session
			cdp_session = await self.browser_session.get_or_create_cdp_session()
			cdp_client = cdp_session.cdp_client
			session_id = cdp_session.session_id

			# Convert scroll deltas to gesture distances
			# Note: synthesizeScrollGesture uses opposite directions:
			# - positive yDistance = scroll UP (opposite of mouseWheel deltaY)
			# - positive xDistance = scroll LEFT (opposite of mouseWheel deltaX)
			# So we negate the values to maintain the same behavior as before
			params: dict[str, float] = {
				'x': float(event.coordinate_x),
				'y': float(event.coordinate_y),
			}
			if event.scroll_x != 0:
				params['xDistance'] = float(-event.scroll_x)
			if event.scroll_y != 0:
				params['yDistance'] = float(-event.scroll_y)

			# Synthesize scroll gesture at the specified coordinates
			await cdp_client.send.Input.synthesizeScrollGesture(
				params=params,  # type: ignore[arg-type]
				session_id=session_id,
			)

			self.logger.debug(
				f'📄 Scrolled at ({event.coordinate_x}, {event.coordinate_y}) by deltaX={event.scroll_x}, deltaY={event.scroll_y}'
			)
			return None
		except Exception as e:
			raise

	# ========== Implementation Methods ==========

	async def _check_element_occlusion(self, backend_node_id: int, x: float, y: float, cdp_session) -> bool:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import ClickService

		Args:
			backend_node_id: The backend node ID of the target element
			x: X coordinate to check
			y: Y coordinate to check
			cdp_session: CDP session to use

		Returns:
			True if element is occluded, False if clickable
		"""
		try:
			session_id = cdp_session.session_id

			# Get target element info for comparison
			target_result = await cdp_session.cdp_client.send.DOM.resolveNode(
				params={'backendNodeId': backend_node_id}, session_id=session_id
			)

			if 'object' not in target_result:
				self.logger.debug('Could not resolve target element, assuming occluded')
				return True

			object_id = target_result['object']['objectId']

			# Get target element info - with shadow DOM support
			target_info_result = await cdp_session.cdp_client.send.Runtime.callFunctionOn(
				params={
					'objectId': object_id,
					'functionDeclaration': """
					function() {
						const getElementInfo = (el) => {
							return {
								tagName: el.tagName,
								id: el.id || '',
								className: el.className || '',
								textContent: (el.textContent || '').substring(0, 100)
							};
						};

						// Check if element is inside a shadow DOM by checking its root node
						const rootNode = this.getRootNode();
						const inShadowDom = rootNode instanceof ShadowRoot;

						// Use appropriate elementFromPoint based on whether we're in shadow DOM
						// document.elementFromPoint doesn't pierce shadow DOM boundaries,
						// so we need to use shadowRoot.elementFromPoint for shadow DOM elements
						let elementAtPoint;
						if (inShadowDom) {
							// For shadow DOM elements, use shadowRoot.elementFromPoint
							elementAtPoint = rootNode.elementFromPoint(arguments[0], arguments[1]);
						} else {
							// For regular DOM elements, use document.elementFromPoint
							elementAtPoint = document.elementFromPoint(arguments[0], arguments[1]);

							// If we got the shadow host, try to pierce into the shadow DOM
							if (elementAtPoint && elementAtPoint.shadowRoot) {
								const shadowElement = elementAtPoint.shadowRoot.elementFromPoint(arguments[0], arguments[1]);
								if (shadowElement) {
									elementAtPoint = shadowElement;
								}
							}
						}

						if (!elementAtPoint) {
							return { targetInfo: getElementInfo(this), isClickable: false, inShadowDom: inShadowDom };
						}

						// Simple containment-based clickability logic
						let isClickable = this === elementAtPoint ||
							this.contains(elementAtPoint) ||
							elementAtPoint.contains(this);

						// Check label-input associations when containment check fails
						if (!isClickable) {
							const target = this;
							const atPoint = elementAtPoint;

							// Case 1: target is <input>, atPoint is its associated <label> (or child of that label)
							if (target.tagName === 'INPUT' && target.id) {
								const escapedId = CSS.escape(target.id);
								const assocLabel = document.querySelector('label[for="' + escapedId + '"]');
								if (assocLabel && (assocLabel === atPoint || assocLabel.contains(atPoint))) {
									isClickable = true;
								}
							}

							// Case 2: target is <input>, atPoint is inside a <label> ancestor that wraps the target
							if (!isClickable && target.tagName === 'INPUT') {
								let ancestor = atPoint;
								for (let i = 0; i < 3 && ancestor; i++) {
									if (ancestor.tagName === 'LABEL' && ancestor.contains(target)) {
										isClickable = true;
										break;
									}
									ancestor = ancestor.parentElement;
								}
							}

							// Case 3: target is <label>, atPoint is the associated <input>
							if (!isClickable && target.tagName === 'LABEL') {
								if (target.htmlFor && atPoint.tagName === 'INPUT' && atPoint.id === target.htmlFor) {
									isClickable = true;
								}
								// Also check if atPoint is an input inside the label
								if (!isClickable && atPoint.tagName === 'INPUT' && target.contains(atPoint)) {
									isClickable = true;
								}
							}
						}

						return {
							targetInfo: getElementInfo(this),
							elementAtPointInfo: getElementInfo(elementAtPoint),
							isClickable: isClickable,
							inShadowDom: inShadowDom
						};
					}
					""",
					'arguments': [{'value': x}, {'value': y}],
					'returnByValue': True,
				},
				session_id=session_id,
			)

			if 'result' not in target_info_result or 'value' not in target_info_result['result']:
				self.logger.debug('Could not get target element info, assuming occluded')
				return True

			target_data = target_info_result['result']['value']
			is_clickable = target_data.get('isClickable', False)
			in_shadow_dom = target_data.get('inShadowDom', False)

			if is_clickable:
				shadow_info = ' (in shadow DOM)' if in_shadow_dom else ''
				self.logger.debug(f'Element is clickable (target, contained, or semantically related){shadow_info}')
				return False
			else:
				target_info = target_data.get('targetInfo', {})
				element_at_point_info = target_data.get('elementAtPointInfo', {})
				shadow_info = ' [shadow DOM]' if in_shadow_dom else ''
				self.logger.debug(
					f'Element is occluded{shadow_info}. Target: {target_info.get("tagName", "unknown")} '
					f'(id={target_info.get("id", "none")}), '
					f'ElementAtPoint: {element_at_point_info.get("tagName", "unknown")} '
					f'(id={element_at_point_info.get("id", "none")})'
				)
				return True

		except Exception as e:
			self.logger.debug(f'Occlusion check failed: {e}, assuming not occluded')
			return False

	async def _click_element_node_impl(self, element_node) -> dict | None:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import ClickService

		return await ClickService(browser_session=self.browser_session)._click_element_node_impl(element_node)

	async def _click_on_coordinate(
		self,
		coordinate_x: int,
		coordinate_y: int,
		force: bool = False,
		button: Literal['left', 'right', 'middle'] = 'left',
	) -> dict | None:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import ClickService

			if tag_name == 'select':
				msg = f'Cannot click on <select> elements. Use dropdown_options(index={element_node.backend_node_id}) action instead.'
				# Return error dict instead of raising to avoid ERROR logs
				return {'validation_error': msg}

			if tag_name == 'input' and element_type == 'file':
				msg = f'Cannot click on file input element (index={element_node.backend_node_id}). File uploads must be handled using upload_file_to_element action.'
				# Return error dict instead of raising to avoid ERROR logs
				return {'validation_error': msg}

			# Get CDP client with timeout protection
			try:
				cdp_session = await asyncio.wait_for(
					self.browser_session.cdp_client_for_node(element_node),
					timeout=5.0
				)
			except asyncio.TimeoutError:
				self.logger.warning('⏱️ CDP client creation timed out for click operation')
				
				# Mark this as a connection failure for health monitoring
				health_monitor = self.connection_health_monitor
				health_monitor.consecutive_failures += 1
				
				# Try connection recovery before giving up
				self.logger.info('🔧 Attempting connection recovery after CDP timeout...')
				recovery_success = await health_monitor.attempt_connection_recovery()
				
				if recovery_success:
					# Retry CDP client creation after recovery
					try:
						cdp_session = await asyncio.wait_for(
							self.browser_session.cdp_client_for_node(element_node),
							timeout=3.0
						)
						self.logger.info('✅ CDP client creation successful after recovery')
					except Exception as retry_error:
						self.logger.error(f'❌ CDP client creation failed even after recovery: {retry_error}')
						raise Exception('CDP session creation timed out - browser may be unresponsive')
				else:
					raise Exception('CDP session creation timed out - browser may be unresponsive')

			# Step 1: Hover preparation - move mouse to element
			await self._hover_element(element_node, cdp_session)

			# Step 2: Wait for element to be enabled (not disabled)
			await self._wait_element_enabled(element_node, cdp_session)

			# For checkbox/radio: capture pre-click state to verify toggle worked
			is_toggle_element = tag_name == 'input' and element_type in ('checkbox', 'radio')
			pre_click_checked: bool | None = None
			checkbox_object_id: str | None = None
			if is_toggle_element and backend_node_id:
				try:
					resolve_res = await cdp_session.cdp_client.send.DOM.resolveNode(
						params={'backendNodeId': backend_node_id}, session_id=session_id
					)
					obj_info = resolve_res.get('object', {})
					checkbox_object_id = obj_info.get('objectId') if obj_info else None
					if not checkbox_object_id:
						raise Exception('Failed to resolve checkbox element objectId')
					state_res = await cdp_session.cdp_client.send.Runtime.callFunctionOn(
						params={
							'functionDeclaration': 'function() { return this.checked; }',
							'objectId': checkbox_object_id,
							'returnByValue': True,
						},
						session_id=session_id,
					)
					pre_click_checked = state_res.get('result', {}).get('value')
					self.logger.debug(f'Checkbox pre-click state: checked={pre_click_checked}')
				except Exception as e:
					self.logger.debug(f'Could not capture pre-click checkbox state: {e}')

			# Get viewport dimensions for visibility checks
			layout_metrics = await cdp_session.cdp_client.send.Page.getLayoutMetrics(session_id=session_id)
			viewport_width = layout_metrics['layoutViewport']['clientWidth']
			viewport_height = layout_metrics['layoutViewport']['clientHeight']

			# Scroll element into view FIRST before getting coordinates
			try:
				await cdp_session.cdp_client.send.DOM.scrollIntoViewIfNeeded(
					params={'backendNodeId': backend_node_id}, session_id=session_id
				)
				await asyncio.sleep(0.05)  # Wait for scroll to complete
				self.logger.debug('Scrolled element into view before getting coordinates')
			except Exception as e:
				self.logger.debug(f'Failed to scroll element into view: {e}')

			# Get element coordinates using the unified method AFTER scrolling
			element_rect = await self.browser_session.get_element_coordinates(backend_node_id, cdp_session)

			# Convert rect to quads format if we got coordinates
			quads = []
			if element_rect:
				# Convert DOMRect to quad format
				x, y, w, h = element_rect.x, element_rect.y, element_rect.width, element_rect.height
				quads = [
					[
						x,
						y,  # top-left
						x + w,
						y,  # top-right
						x + w,
						y + h,  # bottom-right
						x,
						y + h,  # bottom-left
					]
				]
				self.logger.debug(
					f'Got coordinates from unified method: {element_rect.x}, {element_rect.y}, {element_rect.width}x{element_rect.height}'
				)

			# If we still don't have quads, fall back to JS click
			if not quads:
				self.logger.warning('Could not get element geometry from any method, falling back to JavaScript click')
				try:
					result = await cdp_session.cdp_client.send.DOM.resolveNode(
						params={'backendNodeId': backend_node_id},
						session_id=session_id,
					)
					assert 'object' in result and 'objectId' in result['object'], (
						'Failed to find DOM element based on backendNodeId, maybe page content changed?'
					)
					object_id = result['object']['objectId']

					await cdp_session.cdp_client.send.Runtime.callFunctionOn(
						params={
							'functionDeclaration': 'function() { this.click(); }',
							'objectId': object_id,
						},
						session_id=session_id,
					)
					await asyncio.sleep(0.05)
					# Navigation is handled by BrowserSession via events
					return None
				except Exception as js_e:
					self.logger.warning(f'CDP JavaScript click also failed: {js_e}')
					if 'No node with given id found' in str(js_e):
						raise Exception('Element with given id not found')
					else:
						raise Exception(f'Failed to click element: {js_e}')

			# Find the largest visible quad within the viewport
			best_quad = None
			best_area = 0

			for quad in quads:
				if len(quad) < 8:
					continue

				# Calculate quad bounds
				xs = [quad[i] for i in range(0, 8, 2)]
				ys = [quad[i] for i in range(1, 8, 2)]
				min_x, max_x = min(xs), max(xs)
				min_y, max_y = min(ys), max(ys)

				# Check if quad intersects with viewport
				if max_x < 0 or max_y < 0 or min_x > viewport_width or min_y > viewport_height:
					continue  # Quad is completely outside viewport

				# Calculate visible area (intersection with viewport)
				visible_min_x = max(0, min_x)
				visible_max_x = min(viewport_width, max_x)
				visible_min_y = max(0, min_y)
				visible_max_y = min(viewport_height, max_y)

				visible_width = visible_max_x - visible_min_x
				visible_height = visible_max_y - visible_min_y
				visible_area = visible_width * visible_height

				if visible_area > best_area:
					best_area = visible_area
					best_quad = quad

			if not best_quad:
				# No visible quad found, use the first quad anyway
				best_quad = quads[0]
				self.logger.warning('No visible quad found, using first quad')

			# Calculate center point of the best quad
			center_x = sum(best_quad[i] for i in range(0, 8, 2)) / 4
			center_y = sum(best_quad[i] for i in range(1, 8, 2)) / 4

			# Ensure click point is within viewport bounds
			center_x = max(0, min(viewport_width - 1, center_x))
			center_y = max(0, min(viewport_height - 1, center_y))

			# Check for occlusion before attempting CDP click
			is_occluded = await self._check_element_occlusion(backend_node_id, center_x, center_y, cdp_session)

			if is_occluded:
				self.logger.debug('🚫 Element is occluded, falling back to JavaScript click')
				try:
					result = await cdp_session.cdp_client.send.DOM.resolveNode(
						params={'backendNodeId': backend_node_id},
						session_id=session_id,
					)
					assert 'object' in result and 'objectId' in result['object'], (
						'Failed to find DOM element based on backendNodeId'
					)
					object_id = result['object']['objectId']

					await cdp_session.cdp_client.send.Runtime.callFunctionOn(
						params={
							'functionDeclaration': 'function() { this.click(); }',
							'objectId': object_id,
						},
						session_id=session_id,
					)
					await asyncio.sleep(0.05)
					return None
				except Exception as js_e:
					self.logger.error(f'JavaScript click fallback failed: {js_e}')
					raise Exception(f'Failed to click occluded element: {js_e}')

			# Perform the click using CDP (element is not occluded)
			try:
				self.logger.debug(f'👆 Dragging mouse over element before clicking x: {center_x}px y: {center_y}px ...')
				# Move mouse to element with timeout
				await asyncio.wait_for(
					cdp_session.cdp_client.send.Input.dispatchMouseEvent(
						params={
							'type': 'mouseMoved',
							'x': center_x,
							'y': center_y,
						},
						session_id=session_id,
					),
					timeout=2.0
				)
				await asyncio.sleep(0.05)

				# Mouse down
				self.logger.debug(f'👆🏾 Clicking x: {center_x}px y: {center_y}px ...')
				try:
					await asyncio.wait_for(
						cdp_session.cdp_client.send.Input.dispatchMouseEvent(
							params={
								'type': 'mousePressed',
								'x': center_x,
								'y': center_y,
								'button': 'left',
								'clickCount': 1,
							},
							session_id=session_id,
						),
						timeout=3.0,  # 3 second timeout for mousePressed
					)
					await asyncio.sleep(0.08)
				except TimeoutError:
					self.logger.debug('⏱️ Mouse down timed out (likely due to dialog), continuing...')
					# Don't sleep if we timed out

				# Mouse up
				try:
					await asyncio.wait_for(
						cdp_session.cdp_client.send.Input.dispatchMouseEvent(
							params={
								'type': 'mouseReleased',
								'x': center_x,
								'y': center_y,
								'button': 'left',
								'clickCount': 1,
							},
							session_id=session_id,
						),
						timeout=5.0,  # 5 second timeout for mouseReleased
					)
				except TimeoutError:
					self.logger.debug('⏱️ Mouse up timed out (possibly due to lag or dialog popup), continuing...')

				self.logger.debug('🖱️ Clicked successfully using x,y coordinates')

				# For checkbox/radio: verify state toggled, fall back to JS element.click() if not
				if is_toggle_element and pre_click_checked is not None and checkbox_object_id:
					try:
						await asyncio.sleep(0.05)
						state_res = await cdp_session.cdp_client.send.Runtime.callFunctionOn(
							params={
								'functionDeclaration': 'function() { return this.checked; }',
								'objectId': checkbox_object_id,
								'returnByValue': True,
							},
							session_id=session_id,
						)
						post_click_checked = state_res.get('result', {}).get('value')
						if post_click_checked == pre_click_checked:
							# CDP mouse events didn't toggle the checkbox — try JS element.click()
							self.logger.debug(
								f'Checkbox state unchanged after CDP click (checked={pre_click_checked}), using JS fallback'
							)
							await cdp_session.cdp_client.send.Runtime.callFunctionOn(
								params={'functionDeclaration': 'function() { this.click(); }', 'objectId': checkbox_object_id},
								session_id=session_id,
							)
							await asyncio.sleep(0.05)
							final_res = await cdp_session.cdp_client.send.Runtime.callFunctionOn(
								params={
									'functionDeclaration': 'function() { return this.checked; }',
									'objectId': checkbox_object_id,
									'returnByValue': True,
								},
								session_id=session_id,
							)
							post_click_checked = final_res.get('result', {}).get('value')
						self.logger.debug(f'Checkbox post-click state: checked={post_click_checked}')
						return {'click_x': center_x, 'click_y': center_y, 'checked': post_click_checked}
					except Exception as e:
						self.logger.debug(f'Checkbox state verification failed (non-critical): {e}')

				# Return coordinates as dict for metadata
				return {'click_x': center_x, 'click_y': center_y}

			except (asyncio.TimeoutError, Exception) as e:
				if isinstance(e, asyncio.TimeoutError):
					self.logger.warning('⏱️ CDP click operation timed out, falling back to JavaScript click')
				else:
					self.logger.warning(f'CDP click failed: {type(e).__name__}: {e}')
				
				# Fall back to JavaScript click via CDP with timeout
				try:
					result = await asyncio.wait_for(
						cdp_session.cdp_client.send.DOM.resolveNode(
							params={'backendNodeId': backend_node_id},
							session_id=session_id,
						),
						timeout=3.0
					)
					assert 'object' in result and 'objectId' in result['object'], (
						'Failed to find DOM element based on backendNodeId, maybe page content changed?'
					)
					object_id = result['object']['objectId']

					await asyncio.wait_for(
						cdp_session.cdp_client.send.Runtime.callFunctionOn(
							params={
								'functionDeclaration': 'function() { this.click(); }',
								'objectId': object_id,
							},
							session_id=session_id,
						),
						timeout=3.0
					)

					# Small delay for dialog dismissal
					await asyncio.sleep(0.1)

					return None
				except Exception as js_e:
					self.logger.warning(f'CDP JavaScript click also failed: {js_e}')
					raise Exception(f'Failed to click element: {e}')
			finally:
				# Always re-focus back to original top-level page session context in case click opened a new tab/popup/window/dialog/etc.
				# Use timeout to prevent hanging if dialog is blocking
				try:
					cdp_session = await asyncio.wait_for(self.browser_session.get_or_create_cdp_session(focus=True), timeout=3.0)
					await asyncio.wait_for(
						cdp_session.cdp_client.send.Runtime.runIfWaitingForDebugger(session_id=cdp_session.session_id),
						timeout=2.0,
					)
				except TimeoutError:
					self.logger.debug('⏱️ Refocus after click timed out (page may be blocked by dialog). Continuing...')
				except Exception as e:
					self.logger.debug(f'⚠️ Refocus error (non-critical): {type(e).__name__}: {e}')

		except URLNotAllowedError as e:
			raise e
		except BrowserError as e:
			raise e
		except Exception as e:
			# Extract key element info for error message
			element_info = f'<{element_node.tag_name or "unknown"}'
			if element_node.backend_node_id:
				element_info += f' index={element_node.backend_node_id}'
			element_info += '>'

			# Create helpful error message based on context
			error_detail = f'Failed to click element {element_info}. The element may not be interactable or visible.'

			# Add hint if element has index (common in code-use mode)
			if element_node.backend_node_id:
				error_detail += f' If the page changed after navigation/interaction, the index [{element_node.backend_node_id}] may be stale. Get fresh browser state before retrying.'

			raise BrowserError(
				message=f'Failed to click element: {str(e)}',
				long_term_memory=error_detail,
			)

	async def _click_on_coordinate(self, coordinate_x: int, coordinate_y: int, force: bool = False) -> dict | None:
		"""
		Click directly at coordinates using CDP Input.dispatchMouseEvent.

		Args:
			coordinate_x: X coordinate in viewport
			coordinate_y: Y coordinate in viewport
			force: If True, skip all safety checks (used when force=True in event)

		Returns:
			Dict with click coordinates or None
		"""
		try:
			# Get CDP session
			cdp_session = await self.browser_session.get_or_create_cdp_session()
			session_id = cdp_session.session_id

			self.logger.debug(f'👆 Moving mouse to ({coordinate_x}, {coordinate_y})...')

			# Move mouse to coordinates
			await cdp_session.cdp_client.send.Input.dispatchMouseEvent(
				params={
					'type': 'mouseMoved',
					'x': coordinate_x,
					'y': coordinate_y,
				},
				session_id=session_id,
			)
			await asyncio.sleep(0.05)

			# Mouse down
			self.logger.debug(f'👆🏾 Clicking at ({coordinate_x}, {coordinate_y})...')
			try:
				await asyncio.wait_for(
					cdp_session.cdp_client.send.Input.dispatchMouseEvent(
						params={
							'type': 'mousePressed',
							'x': coordinate_x,
							'y': coordinate_y,
							'button': 'left',
							'clickCount': 1,
						},
						session_id=session_id,
					),
					timeout=3.0,
				)
				await asyncio.sleep(0.05)
			except TimeoutError:
				self.logger.debug('⏱️ Mouse down timed out (likely due to dialog), continuing...')

			# Mouse up
			try:
				await asyncio.wait_for(
					cdp_session.cdp_client.send.Input.dispatchMouseEvent(
						params={
							'type': 'mouseReleased',
							'x': coordinate_x,
							'y': coordinate_y,
							'button': 'left',
							'clickCount': 1,
						},
						session_id=session_id,
					),
					timeout=5.0,
				)
			except TimeoutError:
				self.logger.debug('⏱️ Mouse up timed out (possibly due to lag or dialog popup), continuing...')

			self.logger.debug(f'🖱️ Clicked successfully at ({coordinate_x}, {coordinate_y})')

			# Return coordinates as metadata
			return {'click_x': coordinate_x, 'click_y': coordinate_y}

		except Exception as e:
			self.logger.error(f'Failed to click at coordinates ({coordinate_x}, {coordinate_y}): {type(e).__name__}: {e}')
			raise BrowserError(
				message=f'Failed to click at coordinates: {e}',
				long_term_memory=f'Failed to click at coordinates ({coordinate_x}, {coordinate_y}). The coordinates may be outside viewport or the page may have changed.',
			)

	async def _type_to_page(self, text: str):
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import TypeService

		return await TypeService(browser_session=self.browser_session)._type_to_page(text)

	def _get_char_modifiers_and_vk(self, char: str) -> tuple[int, int, str]:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import TypeService

		return TypeService(browser_session=self.browser_session)._get_char_modifiers_and_vk(char)

	def _get_key_code_for_char(self, char: str) -> str:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import TypeService

		return TypeService(browser_session=self.browser_session)._get_key_code_for_char(char)

	async def _clear_text_field(self, object_id: str, cdp_session) -> bool:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import TypeService

		return await TypeService(browser_session=self.browser_session)._clear_text_field(object_id, cdp_session)

	async def _focus_element_simple(
		self,
		backend_node_id: int,
		object_id: str,
		cdp_session,
		input_coordinates: dict | None = None,
	) -> bool:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import TypeService

		return await TypeService(browser_session=self.browser_session)._focus_element_simple(
			backend_node_id,
			object_id,
			cdp_session,
			input_coordinates=input_coordinates,
		)

	def _requires_direct_value_assignment(self, element_node: EnhancedDOMTreeNode) -> bool:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import TypeService

		return TypeService(browser_session=self.browser_session)._requires_direct_value_assignment(element_node)

	async def _set_value_directly(self, element_node: EnhancedDOMTreeNode, text: str, object_id: str, cdp_session) -> None:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import TypeService

		return await TypeService(browser_session=self.browser_session)._set_value_directly(
			element_node, text, object_id, cdp_session
		)

	async def _input_text_element_node_impl(
		self,
		element_node: EnhancedDOMTreeNode,
		text: str,
		clear: bool = True,
		is_sensitive: bool = False,
	) -> dict | None:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import TypeService

		return await TypeService(browser_session=self.browser_session)._input_text_element_node_impl(
			element_node,
			text,
			clear=clear,
			is_sensitive=is_sensitive,
		)

	async def _trigger_framework_events(self, object_id: str, cdp_session) -> None:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import TypeService

		return await TypeService(browser_session=self.browser_session)._trigger_framework_events(object_id, cdp_session)

	async def _get_element_value(self, object_id: str, cdp_session) -> str | None:
		"""Get the current value/textContent of an element."""
		try:
			get_value_script = """
			function() {
				const element = this;
				if (!element) return null;

				// For input/textarea elements, use .value
				if (element.tagName === 'INPUT' || element.tagName === 'TEXTAREA') {
					return element.value || '';
				}

				// For contenteditable elements, use textContent
				if (element.isContentEditable || element.getAttribute('contenteditable') === 'true') {
					return element.textContent || '';
				}

				// For other elements (e.g., Draft.js divs), try value first, then textContent
				return element.value || element.textContent || '';
			}
			"""

			result = await cdp_session.cdp_client.send.Runtime.callFunctionOn(
				params={
					'objectId': object_id,
					'functionDeclaration': get_value_script,
					'returnByValue': True,
				},
				session_id=cdp_session.session_id,
			)

			return result.get('result', {}).get('value')
		except Exception as e:
			self.logger.debug(f'Failed to get element value: {e}')
			return None

	async def _scroll_with_cdp_gesture(self, pixels: int) -> bool:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import ScrollService

		return await ScrollService(browser_session=self.browser_session)._scroll_with_cdp_gesture(pixels)

	async def _scroll_element_container(self, element_node, pixels: int) -> bool:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import ScrollService

		return await ScrollService(browser_session=self.browser_session)._scroll_element_container(element_node, pixels)

	async def _get_session_id_for_element(self, element_node: EnhancedDOMTreeNode) -> str | None:
		"""Compatibility wrapper for old direct helper callers."""
		from browser_use.browser.services import ScrollService

		return await ScrollService(browser_session=self.browser_session)._get_session_id_for_element(element_node)

	async def on_GoBackEvent(self, event: GoBackEvent) -> None:
		"""Compatibility adapter for legacy event-based back navigation."""
		from browser_use.browser.services import NavigationService

		url = await NavigationService(browser_session=self.browser_session).go_back()
		if url is None:
			self.logger.warning('⚠️ Cannot go back - no previous entry in history')
			return
		self.logger.info(f'🔙 Navigated back to {url}')

	async def on_GoForwardEvent(self, event: GoForwardEvent) -> None:
		"""Compatibility adapter for legacy event-based forward navigation."""
		from browser_use.browser.services import NavigationService

		url = await NavigationService(browser_session=self.browser_session).go_forward()
		if url is None:
			self.logger.warning('⚠️ Cannot go forward - no next entry in history')
			return
		self.logger.info(f'🔜 Navigated forward to {url}')

	async def on_RefreshEvent(self, event: RefreshEvent) -> None:
		"""Compatibility adapter for legacy event-based refresh requests."""
		from browser_use.browser.services import NavigationService

		await NavigationService(browser_session=self.browser_session).refresh()
		self.logger.info('🔄 Target refreshed')

	@observe_debug(ignore_input=True, ignore_output=True, name='wait_event_handler')
	async def on_WaitEvent(self, event: WaitEvent) -> None:
		"""Handle wait request."""
		try:
			# Cap wait time at maximum
			actual_seconds = min(max(event.seconds, 0), event.max_seconds)
			if actual_seconds != event.seconds:
				self.logger.info(f'🕒 Waiting for {actual_seconds} seconds (capped from {event.seconds}s)')
			else:
				self.logger.info(f'🕒 Waiting for {actual_seconds} seconds')

			await asyncio.sleep(actual_seconds)
		except Exception as e:
			raise

	async def on_SendKeysEvent(self, event: SendKeysEvent) -> None:
		"""Compatibility adapter for legacy event-based keyboard requests."""
		from browser_use.browser.services import KeyboardService

		await KeyboardService(browser_session=self.browser_session).send_keys(event.keys)

	async def on_UploadFileEvent(self, event: UploadFileEvent) -> None:
		"""Compatibility adapter for legacy event-based upload requests."""
		from browser_use.browser.services import UploadService

		await UploadService(browser_session=self.browser_session).upload_file(event.node, event.file_path)

	async def on_ScrollToTextEvent(self, event: ScrollToTextEvent) -> None:
		"""Compatibility adapter for legacy event-based scroll-to-text requests."""
		from browser_use.browser.services import ScrollService

		# TODO: handle looking for text inside cross-origin iframes as well

		# Get focused CDP session using public API (validates and waits for recovery if needed)
		cdp_session = await self.browser_session.get_or_create_cdp_session()
		cdp_client = cdp_session.cdp_client
		session_id = cdp_session.session_id

		# Enable DOM
		await cdp_client.send.DOM.enable(session_id=session_id)

		# Get document
		doc = await cdp_client.send.DOM.getDocument(params={'depth': -1}, session_id=session_id)
		root_node_id = doc['root']['nodeId']

		# Search for text using XPath
		search_queries = [
			f'//*[contains(text(), "{event.text}")]',
			f'//*[contains(., "{event.text}")]',
			f'//*[@*[contains(., "{event.text}")]]',
		]

		found = False
		js_result = None
		for query in search_queries:
			try:
				# Perform search
				search_result = await cdp_client.send.DOM.performSearch(params={'query': query}, session_id=session_id)
				search_id = search_result['searchId']
				result_count = search_result['resultCount']

				if result_count > 0:
					# Get the first match
					node_ids = await cdp_client.send.DOM.getSearchResults(
						params={'searchId': search_id, 'fromIndex': 0, 'toIndex': 1},
						session_id=session_id,
					)

					if node_ids['nodeIds']:
						node_id = node_ids['nodeIds'][0]

						# Scroll the element into view
						await cdp_client.send.DOM.scrollIntoViewIfNeeded(params={'nodeId': node_id}, session_id=session_id)

						found = True
						self.logger.debug(f'📜 Scrolled to text: "{event.text}"')
						break

				# Clean up search
				await cdp_client.send.DOM.discardSearchResults(params={'searchId': search_id}, session_id=session_id)
			except Exception as e:
				self.logger.debug(f'Search query failed: {query}, error: {e}')
				continue

		if not found:
			# Fallback: Try JavaScript search
			js_result = await cdp_client.send.Runtime.evaluate(
				params={
					'expression': f'''
							(() => {{
								const walker = document.createTreeWalker(
									document.body,
									NodeFilter.SHOW_TEXT,
									null,
									false
								);
								let node;
								while (node = walker.nextNode()) {{
									if (node.textContent.includes("{event.text}")) {{
										node.parentElement.scrollIntoView({{behavior: 'smooth', block: 'center'}});
										return true;
									}}
								}}
								return false;
							}})()
						'''
				},
				session_id=session_id,
			)

			if js_result.get('result', {}).get('value'):
				self.logger.debug(f'📜 Scrolled to text: "{event.text}" (via JS)')
				return None
			else:
				self.logger.warning(f'⚠️ Text not found: "{event.text}"')
				raise BrowserError(f'Text not found: "{event.text}"', details={'text': event.text})

		# If we got here and found is True, return None (success)
		if found:
			return None
		
		# Check if JavaScript fallback found the text
		if js_result and js_result.get('result', {}).get('value'):
			self.logger.debug(f'📜 Scrolled to text: "{event.text}" (via JS)')
			return None
		
		# Text not found by either method
		self.logger.warning(f'⚠️ Text not found: "{event.text}"')
		raise BrowserError(f'Text not found: "{event.text}"', details={'text': event.text})

	async def on_GetDropdownOptionsEvent(self, event: GetDropdownOptionsEvent) -> dict[str, str]:
		"""Compatibility adapter for legacy event-based dropdown option requests."""
		return await self.get_dropdown_options(event.node)

	async def get_dropdown_options(self, element_node: EnhancedDOMTreeNode) -> dict[str, str]:
		"""Compatibility adapter for direct dropdown option calls that still reference this handler."""
		from browser_use.browser.services import DropdownService

			# Collect nodes to try: primary node first, then controlled node if available
			nodes_to_try = [(element_node, 'primary')]
			if event.controlled_node is not None:
				nodes_to_try.append((event.controlled_node, 'controlled'))

			# Use JavaScript to extract dropdown options
			options_script = """
			function() {
				const startElement = this;

				// Function to check if an element is a dropdown and extract options
				function checkDropdownElement(element) {
					// Check if it's a native select element
					if (element.tagName.toLowerCase() === 'select') {
						return {
							type: 'select',
							options: Array.from(element.options).map((opt, idx) => ({
								text: opt.text.trim(),
								value: opt.value,
								index: idx,
								selected: opt.selected
							})),
							id: element.id || '',
							name: element.name || '',
							source: 'target'
						};
					}

					// Check if it's an ARIA dropdown/menu
					const role = element.getAttribute('role');
					if (role === 'menu' || role === 'listbox' || role === 'combobox') {
						// Find all menu items/options
						const menuItems = element.querySelectorAll('[role="menuitem"], [role="option"]');
						const options = [];

						menuItems.forEach((item, idx) => {
							const text = item.textContent ? item.textContent.trim() : '';
							if (text) {
								options.push({
									text: text,
									value: item.getAttribute('data-value') || text,
									index: idx,
									selected: item.getAttribute('aria-selected') === 'true' || item.classList.contains('selected')
								});
							}
						});

						return {
							type: 'aria',
							options: options,
							id: element.id || '',
							name: element.getAttribute('aria-label') || '',
							source: 'target'
						};
					}

					// Check if it's a Semantic UI dropdown or similar
					if (element.classList.contains('dropdown') || element.classList.contains('ui')) {
						const menuItems = element.querySelectorAll('.item, .option, [data-value]');
						const options = [];

						menuItems.forEach((item, idx) => {
							const text = item.textContent ? item.textContent.trim() : '';
							if (text) {
								options.push({
									text: text,
									value: item.getAttribute('data-value') || text,
									index: idx,
									selected: item.classList.contains('selected') || item.classList.contains('active')
								});
							}
						});

						if (options.length > 0) {
							return {
								type: 'custom',
								options: options,
								id: element.id || '',
								name: element.getAttribute('aria-label') || '',
								source: 'target'
							};
						}
					}

					return null;
				}

				// Function to recursively search children up to specified depth
				function searchChildrenForDropdowns(element, maxDepth, currentDepth = 0) {
					if (currentDepth >= maxDepth) return null;

					// Check all direct children
					for (let child of element.children) {
						// Check if this child is a dropdown
						const result = checkDropdownElement(child);
						if (result) {
							result.source = `child-depth-${currentDepth + 1}`;
							return result;
						}

						// Recursively check this child's children
						const childResult = searchChildrenForDropdowns(child, maxDepth, currentDepth + 1);
						if (childResult) {
							return childResult;
						}
					}

					return null;
				}

				// First check the target element itself
				let dropdownResult = checkDropdownElement(startElement);
				if (dropdownResult) {
					return dropdownResult;
				}

				// If target element is not a dropdown, search children up to depth 4
				dropdownResult = searchChildrenForDropdowns(startElement, 4);
				if (dropdownResult) {
					return dropdownResult;
				}

				return {
					error: `Element and its children (depth 4) are not recognizable dropdown types (tag: ${startElement.tagName}, role: ${startElement.getAttribute('role')}, classes: ${startElement.className})`
				};
			}
			"""

			# Try each node until find options
			last_error = None
			dropdown_data = None
			for current_node, node_type in nodes_to_try:
				# Convert node to object ID for CDP operations
				try:
					object_result = await cdp_session.cdp_client.send.DOM.resolveNode(
						params={'backendNodeId': current_node.backend_node_id}, session_id=cdp_session.session_id
					)
					remote_object = object_result.get('object', {})
					object_id = remote_object.get('objectId')
					if not object_id:
						continue  # try next node
				except Exception:
					continue  # try next node

				result = await cdp_session.cdp_client.send.Runtime.callFunctionOn(
					params={
						'functionDeclaration': options_script,
						'objectId': object_id,
						'returnByValue': True,
					},
					session_id=cdp_session.session_id,
				)

				dropdown_data = result.get('result', {}).get('value', {})

				if dropdown_data.get('error'):
					last_error = dropdown_data['error']
					continue  # try next node

				if not dropdown_data.get('options'):
					continue  # try next node

				# Found options - update source info to indicate which node
				if node_type == 'controlled':
					dropdown_data['source'] = 'aria-controlled'

				break  # success
			else:
				# No nodes had options
				if last_error:
					raise BrowserError(message=last_error, long_term_memory=last_error)
				msg = f'No options found in dropdown at index {index_for_logging}'
				return {
					'error': msg,
					'short_term_memory': msg,
					'long_term_memory': msg,
					'backend_node_id': str(index_for_logging),
				}

			# Format options for display
			formatted_options = []
			for opt in dropdown_data['options']:
				# Use JSON encoding to ensure exact string matching
				encoded_text = json.dumps(opt['text'])
				status = ' (selected)' if opt.get('selected') else ''
				formatted_options.append(f'{opt["index"]}: text={encoded_text}, value={json.dumps(opt["value"])}{status}')

			dropdown_type = dropdown_data.get('type', 'select')
			element_info = f'Index: {index_for_logging}, Type: {dropdown_type}, ID: {dropdown_data.get("id", "none")}, Name: {dropdown_data.get("name", "none")}'
			source_info = dropdown_data.get('source', 'unknown')

			if source_info == 'target':
				msg = f'Found {dropdown_type} dropdown ({element_info}):\n' + '\n'.join(formatted_options)
			else:
				msg = f'Found {dropdown_type} dropdown in {source_info} ({element_info}):\n' + '\n'.join(formatted_options)
			msg += (
				f'\n\nUse the exact text or value string (without quotes) in select_dropdown(index={index_for_logging}, text=...)'
			)

			if source_info == 'target':
				self.logger.info(f'📋 Found {len(dropdown_data["options"])} dropdown options for index {index_for_logging}')
			else:
				self.logger.info(
					f'📋 Found {len(dropdown_data["options"])} dropdown options for index {index_for_logging} in {source_info}'
				)

			# Create structured memory for the response
			short_term_memory = msg
			long_term_memory = f'Got dropdown options for index {index_for_logging}'

			# Return the dropdown data as a dict with structured memory
			return {
				'type': dropdown_type,
				'options': json.dumps(dropdown_data['options']),  # Convert list to JSON string for dict[str, str] type
				'element_info': element_info,
				'source': source_info,
				'formatted_options': '\n'.join(formatted_options),
				'message': msg,
				'short_term_memory': short_term_memory,
				'long_term_memory': long_term_memory,
				'backend_node_id': str(index_for_logging),
			}

		except BrowserError:
			# Re-raise BrowserError as-is to preserve structured memory
			raise
		except TimeoutError:
			msg = f'Failed to get dropdown options for index {index_for_logging} due to timeout.'
			self.logger.error(msg)
			raise BrowserError(message=msg, long_term_memory=msg)
		except Exception as e:
			msg = 'Failed to get dropdown options'
			error_msg = f'{msg}: {str(e)}'
			self.logger.error(error_msg)
			raise BrowserError(
				message=error_msg, long_term_memory=f'Failed to get dropdown options for index {index_for_logging}.'
			)

	async def _handle_aria_combobox_options(
		self,
		cdp_session,
		object_id: str,
		combobox_info: dict,
		index_for_logging: int | str,
	) -> dict[str, str]:
		"""Handle ARIA combobox elements with options in a separate listbox element.

		ARIA comboboxes (role="combobox") have options in a separate element referenced
		by aria-controls. Options may only be rendered when the combobox is expanded.

		This method:
		1. Expands the combobox if collapsed (by clicking/focusing it)
		2. Waits for options to render
		3. Finds options in the aria-controls referenced element
		4. Collapses the combobox after extracting options
		"""
		aria_controls_id = combobox_info.get('ariaControls')
		was_expanded = combobox_info.get('isExpanded', False)

		# If combobox is collapsed, expand it first to trigger option rendering
		if not was_expanded:
			# Use more robust expansion: dispatch proper DOM events that trigger event listeners
			expand_script = """
			function() {
				const element = this;
				
				// Dispatch focus event properly
				const focusEvent = new FocusEvent('focus', { bubbles: true, cancelable: true });
				element.dispatchEvent(focusEvent);
				
				// Also call native focus
				element.focus();
				
				// Dispatch focusin event (bubbles, unlike focus)
				const focusInEvent = new FocusEvent('focusin', { bubbles: true, cancelable: true });
				element.dispatchEvent(focusInEvent);
				
				// For some comboboxes, a click is needed
				const clickEvent = new MouseEvent('click', {
					bubbles: true,
					cancelable: true,
					view: window
				});
				element.dispatchEvent(clickEvent);
				
				// Some comboboxes respond to mousedown
				const mousedownEvent = new MouseEvent('mousedown', {
					bubbles: true,
					cancelable: true,
					view: window
				});
				element.dispatchEvent(mousedownEvent);
				
				return {
					success: true,
					ariaExpanded: element.getAttribute('aria-expanded')
				};
			}
			"""
			await cdp_session.cdp_client.send.Runtime.callFunctionOn(
				params={
					'functionDeclaration': expand_script,
					'objectId': object_id,
					'returnByValue': True,
				},
				session_id=cdp_session.session_id,
			)
			await asyncio.sleep(0.5)

		# Now extract options from the aria-controls referenced element
		extract_options_script = """
		function(ariaControlsId) {
			const combobox = this;
			
			// Find the listbox element referenced by aria-controls
			const listbox = document.getElementById(ariaControlsId);
			
			if (!listbox) {
				return {
					error: `Could not find listbox element with id "${ariaControlsId}" referenced by aria-controls`,
					ariaControlsId: ariaControlsId
				};
			}
			
			// Find all option elements in the listbox
			const optionElements = listbox.querySelectorAll('[role="option"]');
			const options = [];
			
			optionElements.forEach((item, idx) => {
				const text = item.textContent ? item.textContent.trim() : '';
				if (text) {
					options.push({
						text: text,
						value: item.getAttribute('data-value') || item.getAttribute('value') || text,
						index: idx,
						selected: item.getAttribute('aria-selected') === 'true' || item.classList.contains('selected')
					});
				}
			});
			
			// If no options with role="option", try other common patterns
			if (options.length === 0) {
				// Try li elements inside
				const liElements = listbox.querySelectorAll('li');
				liElements.forEach((item, idx) => {
					const text = item.textContent ? item.textContent.trim() : '';
					if (text) {
						options.push({
							text: text,
							value: item.getAttribute('data-value') || item.getAttribute('value') || text,
							index: idx,
							selected: item.getAttribute('aria-selected') === 'true' || item.classList.contains('selected')
						});
					}
				});
			}
			
			return {
				type: 'aria-combobox',
				options: options,
				id: combobox.id || '',
				name: combobox.getAttribute('aria-label') || combobox.getAttribute('name') || '',
				listboxId: ariaControlsId,
				source: 'aria-controls'
			};
		}
		"""

		result = await cdp_session.cdp_client.send.Runtime.callFunctionOn(
			params={
				'functionDeclaration': extract_options_script,
				'objectId': object_id,
				'arguments': [{'value': aria_controls_id}],
				'returnByValue': True,
			},
			session_id=cdp_session.session_id,
		)

		dropdown_data = result.get('result', {}).get('value', {})

		# Collapse the combobox if we expanded it (blur to close)
		if not was_expanded:
			collapse_script = """
			function() {
				this.blur();
				// Also dispatch escape key to close dropdowns
				const escEvent = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true });
				this.dispatchEvent(escEvent);
				return true;
			}
			"""
			await cdp_session.cdp_client.send.Runtime.callFunctionOn(
				params={
					'functionDeclaration': collapse_script,
					'objectId': object_id,
					'returnByValue': True,
				},
				session_id=cdp_session.session_id,
			)

		# Handle errors
		if dropdown_data.get('error'):
			raise BrowserError(message=dropdown_data['error'], long_term_memory=dropdown_data['error'])

		if not dropdown_data.get('options'):
			msg = f'No options found in ARIA combobox at index {index_for_logging} (listbox: {aria_controls_id})'
			return {
				'error': msg,
				'short_term_memory': msg,
				'long_term_memory': msg,
				'backend_node_id': str(index_for_logging),
			}

		# Format options for display
		formatted_options = []
		for opt in dropdown_data['options']:
			encoded_text = json.dumps(opt['text'])
			status = ' (selected)' if opt.get('selected') else ''
			formatted_options.append(f'{opt["index"]}: text={encoded_text}, value={json.dumps(opt["value"])}{status}')

		dropdown_type = dropdown_data.get('type', 'aria-combobox')
		element_info = f'Index: {index_for_logging}, Type: {dropdown_type}, ID: {dropdown_data.get("id", "none")}, Name: {dropdown_data.get("name", "none")}'
		source_info = f'aria-controls → {aria_controls_id}'

		msg = f'Found {dropdown_type} dropdown ({element_info}):\n' + '\n'.join(formatted_options)
		msg += f'\n\nUse the exact text or value string (without quotes) in select_dropdown(index={index_for_logging}, text=...)'

		self.logger.info(f'📋 Found {len(dropdown_data["options"])} options in ARIA combobox at index {index_for_logging}')

		return {
			'type': dropdown_type,
			'options': json.dumps(dropdown_data['options']),
			'element_info': element_info,
			'source': source_info,
			'formatted_options': '\n'.join(formatted_options),
			'message': msg,
			'short_term_memory': msg,
			'long_term_memory': f'Got dropdown options for ARIA combobox at index {index_for_logging}',
			'backend_node_id': str(index_for_logging),
		}

	async def _handle_click_and_discover_options(
		self,
		cdp_session,
		object_id: str,
		index_for_logging: int | str,
		element_node=None,
	) -> dict[str, str] | None:
		"""General fallback for custom dropdowns that render options into a portal after being clicked.

		Works for any framework whose options carry standard ARIA roles ([role="option"] or
		[role="menuitem"]) in the overlay — including Quasar, MUI, Ant Design, and others.

		Returns a standard options dict on success, or None if no options were discovered
		(so the caller can raise the original error).
		"""
		# Check if options are already in the DOM before clicking (e.g. pre-opened demos).
		pre_check_script = """
		(function() {
			const items = document.querySelectorAll('[role="option"], [role="menuitem"]');
			return items.length > 0;
		})()
		"""
		pre_check = await cdp_session.cdp_client.send.Runtime.evaluate(
			params={'expression': pre_check_script, 'returnByValue': True},
			session_id=cdp_session.session_id,
		)
		already_open = pre_check.get('result', {}).get('value', False)

		if not already_open:
			# Step 1: try a JS-dispatched click (works for most frameworks).
			await cdp_session.cdp_client.send.Runtime.callFunctionOn(
				params={
					'functionDeclaration': """
					function() {
						this.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window }));
						this.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
						return true;
					}
					""",
					'objectId': object_id,
					'returnByValue': True,
				},
				session_id=cdp_session.session_id,
			)
			await asyncio.sleep(0.5)

			# Step 2: if no options appeared yet, fall back to a trusted CDP click.
			# Some frameworks (e.g. Headless UI) check event.isTrusted and ignore
			# JS-dispatched events. CDP Input events are always trusted.
			check_result = await cdp_session.cdp_client.send.Runtime.evaluate(
				params={
					'expression': "document.querySelectorAll('[role=\"option\"], [role=\"menuitem\"]').length",
					'returnByValue': True,
				},
				session_id=cdp_session.session_id,
			)
			if not check_result.get('result', {}).get('value', 0):
				# Trusted CDP click: mirrors how on_ClickElementEvent works.
				# 1. Scroll element into view so coordinates are in the viewport.
				# 2. Get viewport-relative coords via get_element_coordinates (uses
				#    DOM.getContentQuads which accounts for scroll, unlike getBoxModel).
				# 3. Dispatch Input events via cdp_session (the element's own frame session)
				#    so coordinates are interpreted in frame-local viewport space — correct
				#    for both main-frame and iframe elements.
				try:
					if element_node is None:
						raise ValueError('No element node available')
					await cdp_session.cdp_client.send.DOM.scrollIntoViewIfNeeded(
						params={'backendNodeId': element_node.backend_node_id},
						session_id=cdp_session.session_id,
					)
					await asyncio.sleep(0.05)
				except Exception:
					pass

				element_rect = None
				if element_node is not None:
					try:
						element_rect = await self.browser_session.get_element_coordinates(
							element_node.backend_node_id, cdp_session
						)
					except Exception:
						pass

				if element_rect and element_rect.width > 0 and element_rect.height > 0:
					x = round(element_rect.x + element_rect.width / 2)
					y = round(element_rect.y + element_rect.height / 2)
					await cdp_session.cdp_client.send.Input.dispatchMouseEvent(
						params={'type': 'mouseMoved', 'x': x, 'y': y},
						session_id=cdp_session.session_id,
					)
					await asyncio.sleep(0.05)
					await cdp_session.cdp_client.send.Input.dispatchMouseEvent(
						params={'type': 'mousePressed', 'x': x, 'y': y, 'button': 'left', 'clickCount': 1},
						session_id=cdp_session.session_id,
					)
					await asyncio.sleep(0.05)
					await cdp_session.cdp_client.send.Input.dispatchMouseEvent(
						params={'type': 'mouseReleased', 'x': x, 'y': y, 'button': 'left', 'clickCount': 1},
						session_id=cdp_session.session_id,
					)
					await asyncio.sleep(0.5)

		# Query for option elements rendered by the portal.
		# Prefer role="option" (most ARIA-compliant frameworks), fall back to role="menuitem".
		extract_script = """
		(function() {
			let items = Array.from(document.querySelectorAll('[role="option"]'));
			if (!items.length) {
				items = Array.from(document.querySelectorAll('[role="menuitem"]'));
			}
			if (!items.length) return null;

			const options = [];
			items.forEach((item, idx) => {
				const text = item.textContent ? item.textContent.trim() : '';
				if (text) {
					options.push({
						text: text,
						value: item.getAttribute('data-value') || item.getAttribute('value') || text,
						index: idx,
						selected: item.getAttribute('aria-selected') === 'true' || item.classList.contains('selected')
					});
				}
			});
			return options.length ? options : null;
		})()
		"""
		menu_result = await cdp_session.cdp_client.send.Runtime.evaluate(
			params={'expression': extract_script, 'returnByValue': True},
			session_id=cdp_session.session_id,
		)
		menu_items = menu_result.get('result', {}).get('value') or []

		# Close the overlay only if we opened it
		if not already_open:
			await cdp_session.cdp_client.send.Runtime.evaluate(
				params={
					'expression': "document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))",
					'returnByValue': True,
				},
				session_id=cdp_session.session_id,
			)

		if not menu_items:
			return None

		formatted_options = []
		for opt in menu_items:
			encoded_text = json.dumps(opt['text'])
			status = ' (selected)' if opt.get('selected') else ''
			formatted_options.append(f'{opt["index"]}: text={encoded_text}, value={json.dumps(opt["value"])}{status}')

		element_info = f'Index: {index_for_logging}, Type: custom, ID: none, Name: none'
		msg = f'Found custom dropdown ({element_info}):\n' + '\n'.join(formatted_options)
		msg += f'\n\nUse the exact text or value string (without quotes) in select_dropdown(index={index_for_logging}, text=...)'

		self.logger.info(
			f'📋 Found {len(menu_items)} options via click-and-discover for index {index_for_logging}'
		)

		return {
			'type': 'custom',
			'options': json.dumps(menu_items),
			'element_info': element_info,
			'source': 'click-and-discover',
			'formatted_options': '\n'.join(formatted_options),
			'message': msg,
			'short_term_memory': msg,
			'long_term_memory': f'Got dropdown options for index {index_for_logging}',
			'backend_node_id': str(index_for_logging),
		}

	async def on_SelectDropdownOptionEvent(self, event: SelectDropdownOptionEvent) -> dict[str, str]:
		"""Compatibility adapter for legacy event-based dropdown selection requests."""
		return await self.select_dropdown_option(event.node, event.text)

	async def select_dropdown_option(self, element_node: EnhancedDOMTreeNode, target_text: str) -> dict[str, str]:
		"""Compatibility adapter for direct dropdown selection calls that still reference this handler."""
		from browser_use.browser.services import DropdownService

			# Collect nodes to try: primary node first, then controlled node if available
			nodes_to_try = [(element_node, 'primary')]
			if event.controlled_node is not None:
				nodes_to_try.append((event.controlled_node, 'controlled'))

			# Use JavaScript to select the option
			selection_script = """
				function(targetText) {
					const startElement = this;

					// Function to attempt selection on a dropdown element
					function attemptSelection(element) {
						// Handle native select elements
						if (element.tagName.toLowerCase() === 'select') {
							const options = Array.from(element.options);
							const targetTextLower = targetText.toLowerCase();

							for (const option of options) {
								const optionTextLower = option.text.trim().toLowerCase();
								const optionValueLower = option.value.toLowerCase();

								// Match against both text and value (case-insensitive)
								if (optionTextLower === targetTextLower || optionValueLower === targetTextLower) {
									const expectedValue = option.value;

									// Focus the element FIRST (important for Svelte/Vue/React and other reactive frameworks)
									// This simulates the user focusing on the dropdown before changing it
									element.focus();

									// Then set the value using multiple methods for maximum compatibility
									element.value = expectedValue;
									option.selected = true;
									element.selectedIndex = option.index;

									// Trigger all necessary events for reactive frameworks
									// 1. input event - critical for Vue's v-model and Svelte's bind:value
									const inputEvent = new Event('input', { bubbles: true, cancelable: true });
									element.dispatchEvent(inputEvent);

									// 2. change event - traditional form validation and framework reactivity
									const changeEvent = new Event('change', { bubbles: true, cancelable: true });
									element.dispatchEvent(changeEvent);

									// 3. blur event - completes the interaction, triggers validation
									element.blur();

									// Verification: Check if the selection actually stuck (avoid intercepting and resetting the value)
									if (element.value !== expectedValue) {
										// Selection was reverted - need to try clicking instead
										return {
											success: false,
											error: `Selection was set but reverted by page framework. The dropdown may require clicking.`,
											selectionReverted: true,
											targetOption: {
												text: option.text.trim(),
												value: expectedValue,
												index: option.index
											},
											availableOptions: Array.from(element.options).map(opt => ({
												text: opt.text.trim(),
												value: opt.value
											}))
										};
									}

									return {
										success: true,
										message: `Selected option: ${option.text.trim()} (value: ${option.value})`,
										value: option.value
									};
								}
							}

							// Return available options as separate field
							const availableOptions = options.map(opt => ({
								text: opt.text.trim(),
								value: opt.value
							}));

							return {
								success: false,
								error: `Option with text or value '${targetText}' not found in select element`,
								availableOptions: availableOptions
							};
						}

						// Handle ARIA dropdowns/menus
						const role = element.getAttribute('role');
						if (role === 'menu' || role === 'listbox' || role === 'combobox') {
							const menuItems = element.querySelectorAll('[role="menuitem"], [role="option"]');
							const targetTextLower = targetText.toLowerCase();

							for (const item of menuItems) {
								if (item.textContent) {
									const itemTextLower = item.textContent.trim().toLowerCase();
									const itemValueLower = (item.getAttribute('data-value') || '').toLowerCase();

									// Match against both text and data-value (case-insensitive)
									if (itemTextLower === targetTextLower || itemValueLower === targetTextLower) {
										// Clear previous selections
										menuItems.forEach(mi => {
											mi.setAttribute('aria-selected', 'false');
											mi.classList.remove('selected');
										});

										// Select this item
										item.setAttribute('aria-selected', 'true');
										item.classList.add('selected');

										// Trigger click and change events
										item.click();
										const clickEvent = new MouseEvent('click', { view: window, bubbles: true, cancelable: true });
										item.dispatchEvent(clickEvent);

										return {
											success: true,
											message: `Selected ARIA menu item: ${item.textContent.trim()}`
										};
									}
								}
							}

							// Return available options as separate field
							const availableOptions = Array.from(menuItems).map(item => ({
								text: item.textContent ? item.textContent.trim() : '',
								value: item.getAttribute('data-value') || ''
							})).filter(opt => opt.text || opt.value);

							return {
								success: false,
								error: `Menu item with text or value '${targetText}' not found`,
								availableOptions: availableOptions
							};
						}

						// Handle Semantic UI or custom dropdowns
						if (element.classList.contains('dropdown') || element.classList.contains('ui')) {
							const menuItems = element.querySelectorAll('.item, .option, [data-value]');
							const targetTextLower = targetText.toLowerCase();

							for (const item of menuItems) {
								if (item.textContent) {
									const itemTextLower = item.textContent.trim().toLowerCase();
									const itemValueLower = (item.getAttribute('data-value') || '').toLowerCase();

									// Match against both text and data-value (case-insensitive)
									if (itemTextLower === targetTextLower || itemValueLower === targetTextLower) {
										// Clear previous selections
										menuItems.forEach(mi => {
											mi.classList.remove('selected', 'active');
										});

										// Select this item
										item.classList.add('selected', 'active');

										// Update dropdown text if there's a text element
										const textElement = element.querySelector('.text');
										if (textElement) {
											textElement.textContent = item.textContent.trim();
										}

										// Trigger click and change events
										item.click();
										const clickEvent = new MouseEvent('click', { view: window, bubbles: true, cancelable: true });
										item.dispatchEvent(clickEvent);

										// Also dispatch on the main dropdown element
										const dropdownChangeEvent = new Event('change', { bubbles: true });
										element.dispatchEvent(dropdownChangeEvent);

										return {
											success: true,
											message: `Selected custom dropdown item: ${item.textContent.trim()}`
										};
									}
								}
							}

							// Return available options as separate field
							const availableOptions = Array.from(menuItems).map(item => ({
								text: item.textContent ? item.textContent.trim() : '',
								value: item.getAttribute('data-value') || ''
							})).filter(opt => opt.text || opt.value);

							return {
								success: false,
								error: `Custom dropdown item with text or value '${targetText}' not found`,
								availableOptions: availableOptions
							};
						}

						return null; // Not a dropdown element
					}

					// Function to recursively search children for dropdowns
					function searchChildrenForSelection(element, maxDepth, currentDepth = 0) {
						if (currentDepth >= maxDepth) return null;

						// Check all direct children
						for (let child of element.children) {
							// Try selection on this child
							const result = attemptSelection(child);
							if (result && result.success) {
								return result;
							}

							// Recursively check this child's children
							const childResult = searchChildrenForSelection(child, maxDepth, currentDepth + 1);
							if (childResult && childResult.success) {
								return childResult;
							}
						}

						return null;
					}

					// First try the target element itself
					let selectionResult = attemptSelection(startElement);
					if (selectionResult) {
						// If attemptSelection returned a result (success or failure), use it
						// Don't search children if we found a dropdown element but selection failed
						return selectionResult;
					}

					// Only search children if target element is not a dropdown element
					selectionResult = searchChildrenForSelection(startElement, 4);
					if (selectionResult && selectionResult.success) {
						return selectionResult;
					}

					return {
						success: false,
						error: `Element and its children (depth 4) do not contain a dropdown with option '${targetText}' (tag: ${startElement.tagName}, role: ${startElement.getAttribute('role')}, classes: ${startElement.className})`
					};
				}
				"""

			# Try each node until selection succeeds
			last_error_result = None
			selection_result = None
			for current_node, node_type in nodes_to_try:
				# Convert node to object ID for CDP operations
				try:
					object_result = await cdp_session.cdp_client.send.DOM.resolveNode(
						params={'backendNodeId': current_node.backend_node_id}, session_id=cdp_session.session_id
					)
					remote_object = object_result.get('object', {})
					object_id = remote_object.get('objectId')
					if not object_id:
						continue  # try next node
				except Exception:
					continue  # try next node

				try:
					result = await cdp_session.cdp_client.send.Runtime.callFunctionOn(
						params={
							'functionDeclaration': selection_script,
							'arguments': [{'value': target_text}],
							'objectId': object_id,
							'returnByValue': True,
						},
						session_id=cdp_session.session_id,
					)

				# If selection failed and all options are empty, the dropdown may be lazily populated.
				# Focus the element (triggers lazy loaders) and retry once after a wait.
				if not selection_result.get('success'):
					available_options = selection_result.get('availableOptions', [])
					all_empty = available_options and all(
						(not opt.get('text', '').strip() and not opt.get('value', '').strip())
						if isinstance(opt, dict)
						else not str(opt).strip()
						for opt in available_options
					)
					if all_empty:
						self.logger.info(
							'⚠️ All dropdown options are empty — options may be lazily loaded. Focusing element and retrying...'
						)

						# Use element.focus() only — no synthetic mouse events that leak isTrusted=false
						try:
							await cdp_session.cdp_client.send.Runtime.callFunctionOn(
								params={
									'functionDeclaration': 'function() { this.focus(); }',
									'objectId': object_id,
								},
								session_id=cdp_session.session_id,
							)
						except Exception:
							pass  # non-fatal, best-effort

						await asyncio.sleep(1.0)

						retry_result = await cdp_session.cdp_client.send.Runtime.callFunctionOn(
							params={
								'functionDeclaration': selection_script,
								'arguments': [{'value': target_text}],
								'objectId': object_id,
								'returnByValue': True,
							},
							session_id=cdp_session.session_id,
						)
						selection_result = retry_result.get('result', {}).get('value', {})

				# Check if selection was reverted by framework - try clicking as fallback
				if selection_result.get('selectionReverted'):
					self.logger.info('⚠️ Selection was reverted by page framework, trying click fallback...')
					target_option = selection_result.get('targetOption', {})
					option_index = target_option.get('index', 0)

					# Try clicking on the option element directly
					click_fallback_script = """
					function(optionIndex) {
						const select = this;
						if (select.tagName.toLowerCase() !== 'select') return { success: false, error: 'Not a select element' };

						const option = select.options[optionIndex];
						if (!option) return { success: false, error: 'Option not found at index ' + optionIndex };

						// Method 1: Try using the native selectedIndex setter with a small delay
						const originalValue = select.value;

						// Simulate opening the dropdown (some frameworks need this)
						select.focus();
						const mouseDown = new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window });
						select.dispatchEvent(mouseDown);

						// Set using selectedIndex (more reliable for some frameworks)
						select.selectedIndex = optionIndex;

						// Click the option
						option.selected = true;
						const optionClick = new MouseEvent('click', { bubbles: true, cancelable: true, view: window });
						option.dispatchEvent(optionClick);

						// Close dropdown
						const mouseUp = new MouseEvent('mouseup', { bubbles: true, cancelable: true, view: window });
						select.dispatchEvent(mouseUp);

						// Fire change event
						const changeEvent = new Event('change', { bubbles: true, cancelable: true });
						select.dispatchEvent(changeEvent);

						// Blur to finalize
						select.blur();

						// Verify
						if (select.value === option.value || select.selectedIndex === optionIndex) {
							return {
								success: true,
								message: 'Selected via click fallback: ' + option.text.trim(),
								value: option.value
							};
						}

						return {
							success: false,
							error: 'Click fallback also failed - framework may block all programmatic selection',
							finalValue: select.value,
							expectedValue: option.value
						};
					}
					"""

					fallback_result = await cdp_session.cdp_client.send.Runtime.callFunctionOn(
						params={
							'functionDeclaration': click_fallback_script,
							'arguments': [{'value': option_index}],
							'objectId': object_id,
							'returnByValue': True,
						},
						session_id=cdp_session.session_id,
					)

					fallback_data = fallback_result.get('result', {}).get('value', {})
					if fallback_data.get('success'):
						msg = fallback_data.get('message', f'Selected option via click: {target_text}')
						self.logger.info(f'✅ {msg}')
						return {
							'success': 'true',
							'message': msg,
							'value': fallback_data.get('value', target_text),
							'backend_node_id': str(index_for_logging),
						}
					else:
						self.logger.warning(f'⚠️ Click fallback also failed: {fallback_data.get("error", "unknown")}')
						# Continue to error handling below

				if selection_result.get('success'):
					msg = selection_result.get('message', f'Selected option: {target_text}')
					self.logger.debug(f'{msg}')

					if selection_result.get('success'):
						break  # success, exit loop

					# If options were found but selection failed, don't try other nodes
					if selection_result.get('availableOptions'):
						last_error_result = selection_result
						break  # exit loop - found options but wrong text

					# No options found in this node, try next
					last_error_result = selection_result
				except Exception:
					continue  # try next node
			else:
				# Loop completed without success
				if last_error_result:
					selection_result = last_error_result
				else:
					selection_result = {'success': False, 'error': f'Failed to select option: {target_text}'}

			if selection_result.get('success'):
				msg = selection_result.get('message', f'Selected option: {target_text}')
				self.logger.debug(f'{msg}')

				# Return the result as a dict
				return {
					'success': 'true',
					'message': msg,
					'value': selection_result.get('value', target_text),
					'backend_node_id': str(index_for_logging),
				}
			else:
				error_msg = selection_result.get('error', f'Failed to select option: {target_text}')
				available_options = selection_result.get('availableOptions', [])
				self.logger.error(f'❌ {error_msg}')
				self.logger.debug(f'Available options from JavaScript: {available_options}')

				# If available options, return structured error data
				if available_options:
					# Format options for short_term_memory (simple bulleted list)
					short_term_options = []
					for opt in available_options:
						if isinstance(opt, dict):
							text = opt.get('text', '').strip()
							value = opt.get('value', '').strip()
							if text:
								short_term_options.append(f'- {text}')
							elif value:
								short_term_options.append(f'- {value}')
						elif isinstance(opt, str):
							short_term_options.append(f'- {opt}')

					if short_term_options:
						short_term_memory = 'Available dropdown options  are:\n' + '\n'.join(short_term_options)
						long_term_memory = (
							f"Couldn't select the dropdown option as '{target_text}' is not one of the available options."
						)

						# Return error result with structured memory instead of raising exception
						return {
							'success': 'false',
							'error': error_msg,
							'short_term_memory': short_term_memory,
							'long_term_memory': long_term_memory,
							'backend_node_id': str(index_for_logging),
						}

				# Fallback to regular error result if no available options
				return {
					'success': 'false',
					'error': error_msg,
					'backend_node_id': str(index_for_logging),
				}

		except Exception as e:
			error_msg = f'Failed to select dropdown option "{target_text}" for element {index_for_logging}: {str(e)}'
			self.logger.error(error_msg)
			raise ValueError(error_msg) from e
