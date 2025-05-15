# import asyncio
# import json
# from asyncio import Queue
# from collections.abc import AsyncGenerator
# from typing import Any

# # Framework imports
# from ..enhanced_logger import get_logger

# logger = get_logger()


# class StreamCoordinator:
#     """
#     Processes the execution chunk queue during streaming operations.

#     Consumes chunks and sentinels from tools/sub-agents, yields the chunks
#     to the caller, and collects final results/errors required for history.
#     """

#     # Consider making timeouts configurable
#     DEFAULT_ITEM_TIMEOUT = 10.0  # Timeout for waiting for the *next* item
#     # Max total time could be dependent on number of expected items?
#     # For simplicity, let's use a generous fixed total timeout for now.
#     DEFAULT_TOTAL_TIMEOUT = 30.0

#     def __init__(self, chunk_queue: Queue[dict | None]):
#         """
#         Initializes the StreamCoordinator.

#         Args:
#             chunk_queue: The asyncio Queue from which to consume execution chunks.
#         """
#         if not isinstance(chunk_queue, Queue):
#             raise TypeError("chunk_queue must be an asyncio.Queue")
#         self.chunk_queue = chunk_queue
#         self.logger = logger
#         self.logger.debug("StreamCoordinator initialized.")

#     async def process_execution_queue(
#         self, expected_sentinels: int, ids_requiring_history: set[str]
#     ) -> AsyncGenerator[dict[str, Any], dict[str, str]]:
#         """
#         Processes chunks from the execution queue asynchronously.

#         Yields:
#             Individual chunk dictionaries received from the queue (excluding sentinels).

#         Returns:
#              A dictionary containing {tool_call_id: result_content_string} for
#              tool calls that require their final result/error to be added to history.

#         Args:
#             expected_sentinels: The number of None sentinels expected, indicating
#                                 completion of individual tool/sub-agent executions.
#             ids_requiring_history: A set of tool_call_ids whose final 'tool_end'
#                                    or 'error' chunk content should be captured.
#         """
#         results_for_history: dict[str, str] = {}
#         finished_sentinels = 0
#         self.logger.debug(
#             f"StreamCoordinator: Starting queue processing. Expecting {expected_sentinels} sentinel(s). Target IDs: {ids_requiring_history}"
#         )

#         # Use monotonic clock for reliable timeout measurement
#         loop = asyncio.get_running_loop()
#         start_time = loop.time()

#         while True:
#             # --- Timeout Calculation ---
#             elapsed_time = loop.time() - start_time
#             if elapsed_time > self.DEFAULT_TOTAL_TIMEOUT:
#                 self.logger.warning(
#                     f"StreamCoordinator: Total processing time exceeded {self.DEFAULT_TOTAL_TIMEOUT:.1f}s. Breaking loop."
#                 )
#                 break
#             remaining_item_timeout = max(0.1, self.DEFAULT_ITEM_TIMEOUT)
#             remaining_total_timeout = max(
#                 0.1, self.DEFAULT_TOTAL_TIMEOUT - elapsed_time
#             )
#             current_timeout = min(remaining_item_timeout, remaining_total_timeout)

#             # --- Get Item from Queue ---
#             try:
#                 item = await asyncio.wait_for(
#                     self.chunk_queue.get(), timeout=current_timeout
#                 )

#                 if item is None:
#                     # --- Process Sentinel ---
#                     finished_sentinels += 1
#                     self.logger.debug(
#                         f"StreamCoordinator: Received sentinel ({finished_sentinels}/{expected_sentinels})."
#                     )
#                     # Mark as done, but DO NOT break the loop here necessarily
#                     self.chunk_queue.task_done()
#                     # Exit check now moved after processing, based only on sentinel count + timeout/exception
#                     if finished_sentinels >= expected_sentinels:
#                          self.logger.debug(
#                              "All expected sentinels received. Loop will continue until queue timeout or total timeout."
#                          )

#                 elif isinstance(item, dict):
#                     # --- Process Chunk ---
#                     chunk_type = item.get("type")
#                     tool_call_id = item.get("tool_call_id")

#                     # Capture final result/error if required for history
#                     if tool_call_id and tool_call_id in ids_requiring_history:
#                         if chunk_type == "tool_end":
#                             self.logger.debug(
#                                 f"Capturing tool_end content for history (ID: {tool_call_id})."
#                             )
#                             # Use get with default to handle potential missing content key gracefully
#                             results_for_history[tool_call_id] = item.get(
#                                 "content",
#                                 json.dumps(
#                                     {
#                                         "error": "Missing content in tool_end chunk",
#                                         "error_type": "INTERNAL_CHUNK_ERROR",
#                                     }
#                                 ),
#                             )
#                         elif chunk_type == "error":
#                             self.logger.debug(
#                                 f"Capturing error chunk content for history (ID: {tool_call_id})."
#                             )
#                             error_payload = item.get(
#                                 "error", {"message": "Unknown error occurred in chunk"}
#                             )
#                             # Ensure error payload itself is a dict for safe access
#                             if not isinstance(error_payload, dict):
#                                 error_payload = {"message": str(error_payload)}
#                             results_for_history[tool_call_id] = json.dumps(
#                                 {
#                                     "error": error_payload.get(
#                                         "message", "Unknown error"
#                                     ),
#                                     "error_type": error_payload.get(
#                                         "type", "PROCESSING_ERROR"
#                                     ),
#                                 }
#                             )

#                     # Yield the chunk to the caller (ConversationManager)
#                     yield item
#                     # Mark the processed chunk as done
#                     self.chunk_queue.task_done() # Ensure task_done is called for chunks too!
#                 else:
#                     # Log unexpected item type
#                     self.logger.warning(
#                         f"StreamCoordinator: Received unexpected item type from queue: {type(item)}. Skipping."
#                     )
#                     self.chunk_queue.task_done() # Mark unexpected items as done too

#             except asyncio.TimeoutError:
#                 # Timeout waiting for the *next* item
#                 self.logger.warning(
#                     f"StreamCoordinator: Timed out after {current_timeout:.1f}s waiting for next item. Received {finished_sentinels}/{expected_sentinels} sentinels."
#                 )
#                 # If timed out after receiving all sentinels, this is the expected way to finish
#                 if finished_sentinels >= expected_sentinels:
#                     self.logger.debug("Timeout occurred after receiving all sentinels - normal exit condition.")
#                 break  # Exit loop on item timeout
#             except Exception as queue_e:
#                 self.logger.error(
#                     f"StreamCoordinator: Exception during queue processing: {queue_e}",
#                     exc_info=True,
#                 )
#                 # Depending on severity, might want to break or just log and continue
#                 break  # Exit loop on other exceptions

#         # --- Loop Finished ---
#         # Final log summarizing completion status
#         if finished_sentinels < expected_sentinels:
#             self.logger.warning(
#                 f"StreamCoordinator finished processing queue, but received only {finished_sentinels}/{expected_sentinels} expected sentinels."
#             )
#         else:
#             self.logger.debug(
#                 f"StreamCoordinator finished processing queue. Received all {expected_sentinels} expected sentinels."
#             )

#         # Return the collected results for history using generator's return value (PEP 380)
#         return results_for_history
