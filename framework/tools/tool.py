"""
Tool Framework

This module provides a Tool class that inherits from Executable with tool-specific
functionality for function wrapping, schema generation, OpenAI integration, and secure execution.
"""

import json
import inspect
import asyncio
import time
import ast
import uuid
from typing import Any, Dict, List, Optional, Callable, AsyncIterator, AsyncGenerator, Type, get_type_hints
from dataclasses import dataclass

from pydantic import BaseModel, Field, create_model

from ..models.executable import Executable, Event, ExecutionContext, EventMetadata, EventType
from ..models.approval_models import ApprovalConfig  # for type hints only
from ..models.enums import ExecutionType, RetryStrategy
from ..logging.enhanced_logger import get_logger
from ..utils.schema_utils import create_enhanced_pydantic_model_from_signature
from ..llm.retry_manager import RetryManager
from ..services.service_registry import ServiceRegistry

logger = get_logger()


@dataclass
class SecureExecutionResult:
    """Result of secure code execution."""
    success: bool
    result: Any = None
    output: str = ""
    error: Optional[str] = None
    execution_time: float = 0.0


class SecureExecutor:
    """Lightweight secure executor."""
    
    def __init__(self, timeout: float = 10.0):
        self.timeout = timeout
        self._use_wasm = False
        self._executor = None
        self._initialize()
    
    def _initialize(self) -> None:
        """Initialize WASM executor with RestrictedPython fallback."""
        import os
        # Allow disabling WASM via env; default to disabled to improve stability
        disable_wasm = os.getenv("AGENTFLOW_DISABLE_WASM", "true").lower() == "true"
        if disable_wasm:
            self._use_wasm = False
            self._executor = None
            logger.info("WASM executor disabled (AGENTFLOW_DISABLE_WASM=true); using RestrictedPython")
            return
        # Try WASM first when not disabled
        try:
            from wasm_exec import WasmExecutor
            self._executor = WasmExecutor()
            self._use_wasm = True
            logger.info("WASM executor initialized successfully")
            return
        except ImportError:
            logger.debug("WASM executor not available, using RestrictedPython")
        except Exception as e:
            logger.debug(f"WASM executor failed: {e}, using RestrictedPython")

    
    def execute_securely(self, code: str, function_name: str, args: tuple, kwargs: dict, injected_globals: Optional[Dict[str, Any]] = None) -> SecureExecutionResult:
        """Execute function call securely in sandbox."""
        if not self._use_wasm and not self._has_restricted_python():
            # No sandboxing available - execute directly (fallback)
            return self._execute_direct(code, function_name, args, kwargs)
        
        start_time = time.time()
        
        try:
            # Prepare secure execution code
            execution_code = self._prepare_execution_code(code, function_name, args, kwargs)
            
            if self._use_wasm and self._executor:
                # Execute in WASM sandbox
                result = self._executor.exec(execution_code)
                execution_time = time.time() - start_time
                
                return SecureExecutionResult(
                    success=True,
                    result=self._parse_result(result),
                    output=str(result),
                    execution_time=execution_time
                )
            else:
                # Execute with RestrictedPython
                return self._execute_with_restricted_python(execution_code, start_time, injected_globals or {})
                
        except Exception as e:
            execution_time = time.time() - start_time
            return SecureExecutionResult(
                success=False,
                error=f"Secure execution failed: {str(e)}",
                execution_time=execution_time
            )
    
    def _has_restricted_python(self) -> bool:
        """Check if RestrictedPython is available."""
        try:
            import RestrictedPython
            return True
        except ImportError:
            return False
    
    def _prepare_execution_code(self, code: str, function_name: str, args: tuple, kwargs: dict) -> str:
        """Prepare code for secure execution."""
        import json
        
        # Convert arguments to JSON-serializable format
        try:
            args_json = json.dumps(list(args))
            kwargs_json = json.dumps(kwargs)
        except (TypeError, ValueError) as e:
            raise ValueError(f"Function arguments must be JSON-serializable: {e}")
        
        # Escape single quotes in JSON strings
        args_json = args_json.replace("'", "\\'")
        kwargs_json = kwargs_json.replace("'", "\\'")
        
        # Create execution code using triple quotes to avoid quoting issues
        execution_code = f"""\
{code}

# Execute function securely
import json
args = json.loads('{args_json}')
kwargs = json.loads('{kwargs_json}')
result = {function_name}(*args, **kwargs)
print(json.dumps(result) if result is not None else 'null')
"""
        
        return execution_code
    
    def _parse_result(self, result) -> Any:
        """Parse execution result."""
        try:
            # Handle WASM Result objects
            if hasattr(result, 'text'):
                result_str = result.text
            elif hasattr(result, 'output'):
                result_str = result.output
            else:
                result_str = str(result)
            
            if result_str.strip():
                return json.loads(result_str.strip())
            return None
        except json.JSONDecodeError:
            return result_str.strip() if result_str else None
    
    def _execute_with_restricted_python(self, code: str, start_time: float, injected_globals: Dict[str, Any]) -> SecureExecutionResult:
        """Execute code using RestrictedPython."""
        from RestrictedPython import compile_restricted
        from RestrictedPython.Guards import safe_builtins
        from RestrictedPython.PrintCollector import PrintCollector
        
        # Compile with restrictions
        compiled_code = compile_restricted(code, '<string>', 'exec')
        if compiled_code is None:
            return SecureExecutionResult(
                success=False,
                error="Code contains restricted operations",
                execution_time=time.time() - start_time
            )
        
        # Create restricted environment with PrintCollector for print statements
        def _write_(data):
            # not used with PrintCollector; kept for compatibility
            return data
        # Allow a controlled import mechanism for a minimal safe subset used by tools
        allowed_modules = {
            'random': __import__('random'),
            'math': __import__('math'),
            'statistics': __import__('statistics'),
            'json': __import__('json'),
            'datetime': __import__('datetime'),
            'time': __import__('time'),
            'traceback': __import__('traceback'),
        }
        # Optionally allow common data libs when present (used by sandboxed analysis tools)
        for optional_module in ('pandas', 'numpy', 'duckdb', 'os', 'requests', 're', 'json', 'glob', 'math', 'typing', 'scipy', 'scikit-learn', 'nltk', 'statsmodels', 'openpyxl', 'xlrd'):
            try:
                allowed_modules[optional_module] = __import__(optional_module)
            except Exception:
                pass
        # Allow internal data-loading modules for shared DuckDB connection
        try:
            import importlib
            allowed_modules['tools'] = importlib.import_module('tools')
            allowed_modules['tools.data'] = importlib.import_module('tools.data')
            allowed_modules['tools.data.load_data'] = importlib.import_module('tools.data.load_data')
        except Exception:
            pass
        def __import_restricted__(name, globals=None, locals=None, fromlist=(), level=0):
            import importlib as _importlib
            # Exact allow
            if name in allowed_modules:
                return allowed_modules[name]
            # Allow submodules of explicitly allowed top-level modules
            for base in list(allowed_modules.keys()):
                try:
                    if name == base or name.startswith(base + '.'):
                        return _importlib.import_module(name)
                except Exception:
                    continue
            raise ImportError(f"Import of module '{name}' is not allowed")

        restricted_builtins = dict(safe_builtins)
        restricted_builtins['__import__'] = __import_restricted__
        # Add common harmless builtins
        try:
            restricted_builtins['list'] = list
            restricted_builtins['dict'] = dict
            restricted_builtins['len'] = len
            restricted_builtins['range'] = range
            restricted_builtins['min'] = min
            restricted_builtins['max'] = max
            restricted_builtins['sum'] = sum
            restricted_builtins['enumerate'] = enumerate
            restricted_builtins['zip'] = zip
            restricted_builtins['hasattr'] = hasattr
        except Exception:
            pass

        restricted_globals = {
            '__builtins__': restricted_builtins,
            '__name__': '__main__',
            '_print_': PrintCollector,
            '_write_': _write_,
            # RestrictedPython runtime expects _apply_ for function calls
            '_apply_': (lambda f, *a, **kw: f(*a, **kw)),
            # Guards for attribute and item access & iteration
            '_getattr_': (lambda obj, name: getattr(obj, name)),
            '_getitem_': (lambda obj, key: obj[key]),
            '_getiter_': (lambda it: iter(it)),
        }
        # Inject allowed globals (e.g., llm proxy)
        try:
            for k, v in (injected_globals or {}).items():
                # Only allow simple, known-safe names
                if isinstance(k, str) and k.isidentifier():
                    restricted_globals[k] = v
        except Exception:
            pass

        try:
            exec(compiled_code, restricted_globals)
            # Retrieve printed output from PrintCollector (robust across versions)
            output = ''
            # Preferred: RestrictedPython exposes concatenated prints as 'printed'
            printed_buffer = restricted_globals.get('printed')
            if isinstance(printed_buffer, str):
                output = printed_buffer
            elif isinstance(printed_buffer, (list, tuple)):
                try:
                    output = "".join(str(part) for part in printed_buffer)
                except Exception:
                    output = "".join(printed_buffer)
            else:
                # Fallback: Try both legacy and canonical collector names
                output_collector = restricted_globals.get('_print') or restricted_globals.get('_print_')
                if output_collector is not None:
                    try:
                        # Some implementations make the collector callable and return the buffer
                        if callable(output_collector):
                            output = output_collector()
                        # Others expose an explicit method
                        elif hasattr(output_collector, 'get_output'):
                            output = output_collector.get_output()  # type: ignore[attr-defined]
                        elif hasattr(output_collector, 'output'):
                            output = getattr(output_collector, 'output')  # type: ignore[attr-defined]
                        elif hasattr(output_collector, 'read'):
                            output = output_collector.read()  # type: ignore[attr-defined]
                        else:
                            output = str(output_collector)
                    except Exception:
                        output = str(output_collector)

            execution_time = time.time() - start_time
            
            # Parse result from output
            result = self._parse_result(output)
            
            return SecureExecutionResult(
                success=True,
                result=result,
                output=output,
                execution_time=execution_time
            )
            
        except Exception as e:
            execution_time = time.time() - start_time
            return SecureExecutionResult(
                success=False,
                error=f"RestrictedPython execution failed: {str(e)}",
                execution_time=execution_time
            )
        finally:
            pass
    
    def _execute_direct(self, code: str, function_name: str, args: tuple, kwargs: dict) -> SecureExecutionResult:
        """Direct execution fallback when no sandboxing is available."""
        start_time = time.time()
        
        try:
            # Execute code to define function
            namespace = {}
            exec(code, namespace)
            
            # Get the function
            func = namespace.get(function_name)
            if not func:
                return SecureExecutionResult(
                    success=False,
                    error=f"Function '{function_name}' not found",
                    execution_time=time.time() - start_time
                )
            
            # Call function directly
            result = func(*args, **kwargs)
            execution_time = time.time() - start_time
            
            return SecureExecutionResult(
                success=True,
                result=result,
                execution_time=execution_time
            )
            
        except Exception as e:
            execution_time = time.time() - start_time
            return SecureExecutionResult(
                success=False,
                error=f"Direct execution failed: {str(e)}",
                execution_time=execution_time
            )


class Tool(Executable):
    """
    Tool class that wraps functions for execution with schema generation and OpenAI integration.
    
    This class provides tool-specific functionality:
    - Function wrapping and execution
    - Enhanced schema generation with rich type information
    - OpenAI function calling format
    - Tool registration with agents
    - Parameter validation and parsing
    - Retry logic and error handling
    - Secure execution with WASM sandboxing
    """
    
    # Default icon for all tools
    _default_icon = "beaker"
    
    def __init__(
        self,
        name: str,
        description: str,
        func: Optional[Callable[..., Any]] = None,
        function_code: Optional[str] = None,
        tags: Optional[List[str]] = None,
        group: Optional[str] = None,
        icon: Optional[str] = None,
        icon_color: Optional[str] = None,
        animation_type: Optional[str] = None,
        examples: Optional[List[Dict[str, Any]]] = None,
        param_descriptions: Optional[Dict[str, str]] = None,
        # Security options
        secure_execution: bool = True,
        execution_timeout: float = 10.0,
        # Retry configuration
        retry_strategy: Optional[RetryStrategy] = None,
        max_retries: Optional[int] = None,
        retry_delay: Optional[float] = None,
        backoff_factor: Optional[float] = None,
        retry_on_exceptions: Optional[List[Type[Exception]]] = None,
        max_retry_time: Optional[float] = None,
        # Approval configuration
        approval_config: Optional['ApprovalConfig'] = None,
        # Optional runtime configuration
        llm_usage: Optional[Dict[str, Any]] = None,
        credentials: Optional[Dict[str, Any]] = None,
        **kwargs
    ):
        """
        Initialize a Tool with a function to wrap.
        
        Args:
            name: Tool name
            description: Tool description  
            func: Function to wrap (sync or async)
            function_code: Source code for secure execution (optional)
            tags: Tags for categorization
            group: Group for organization
            examples: Usage examples
            param_descriptions: Parameter descriptions for schema generation
            secure_execution: Whether to use secure sandboxed execution
            execution_timeout: Timeout for secure execution
            retry_strategy: Retry strategy (NONE, FIXED, EXPONENTIAL)
            max_retries: Maximum number of retry attempts
            retry_delay: Initial delay between retries in seconds
            backoff_factor: Multiplier for exponential backoff
            retry_on_exceptions: Specific exceptions that trigger retries
            max_retry_time: Maximum total time to spend retrying
            approval_config: Configuration for human approval requirements
            **kwargs: Additional arguments passed to Executable
        """
        # Initialize Executable with shared functionality
        super().__init__(
            name=name,
            description=description,
            icon=icon,
            **kwargs
        )
        
        # Generate unique ID for this tool
        self._id = str(uuid.uuid4())
        
        # Tool-specific attributes
        self.func = func
        self.function_code = function_code
        self.tags = tags or []
        self.group = group
        self.icon = icon or getattr(self.__class__, '_default_icon', None)
        self.icon_color = icon_color
        self.animation_type = animation_type
        self.examples = examples or []
        self.param_descriptions = param_descriptions or {}
        # Optional runtime configuration
        self.llm_usage = llm_usage
        self.credentials = credentials
        
        # Security configuration
        self.secure_execution = secure_execution
        self.execution_timeout = execution_timeout
        self._secure_executor = None
        
        # Retry configuration
        self.retry_strategy = retry_strategy or RetryStrategy.NONE
        self.max_retries = max_retries if max_retries is not None else 3
        self.retry_delay = retry_delay if retry_delay is not None else 0.5
        self.backoff_factor = backoff_factor if backoff_factor is not None else 2.0
        self.retry_on_exceptions = retry_on_exceptions
        self.max_retry_time = max_retry_time
        
        # Approval configuration
        self.approval_config = approval_config
        
        # Validate function or code
        if self.func is None and self.function_code is None:
            raise ValueError("Tool requires either a function or function_code")
        
        # Initialize secure executor if needed
        if self.secure_execution and self.function_code:
            self._secure_executor = SecureExecutor(timeout=self.execution_timeout)
        
        # Analyze function if provided
        if self.func:
            self._is_async = inspect.iscoroutinefunction(self.func)
        else:
            self._is_async = False
        
        # Use provided schema or generate from function signature
        provided_schema = kwargs.get('args_schema')
        if provided_schema is not None:
            self.args_schema = provided_schema
        else:
            # Generate enhanced schema from function signature
            self.args_schema = self._generate_enhanced_schema()
        
        # Infer content type from return type annotation
        self.inferred_content_type = self._infer_content_type()
        
        # Setup retry configuration
        self._retry_config = self._setup_retry_config()
    
    def _generate_enhanced_schema(self) -> Optional[Type]:
        """
        Generate schema using AISuite-style simple validation.
        
        This uses clean, simple schema generation following AISuite patterns.
        """
        if not self.func:
            return None
            
        try:
            from .clean_validation import create_model_from_signature
            
            return create_model_from_signature(
                func=self.func,
                func_name=self.func.__name__,
                param_descriptions=self.param_descriptions
            )
        except Exception as e:
            logger.warning(f"Failed to generate schema for tool '{self.name}': {e}")
            # Fallback to basic schema generation
            return self._generate_basic_schema()
    
    def _generate_basic_schema(self) -> Optional[Type]:
        """
        Fallback basic schema generation if enhanced schema fails.
        """
        if not self.func:
            return None
            
        try:
            sig = inspect.signature(self.func)
            type_hints = get_type_hints(self.func)
            
            fields = {}
            
            for param_name, param in sig.parameters.items():
                # Skip self, cls, *args, and **kwargs parameters
                if param_name in ('self', 'cls'):
                    continue
                if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                    continue
                
                # Get type annotation
                param_type = type_hints.get(param_name, Any)
                
                # Handle default values
                if param.default == param.empty:
                    field_info = Field(description=self.param_descriptions.get(param_name, ""))
                else:
                    field_info = Field(
                        default=param.default,
                        description=self.param_descriptions.get(param_name, "")
                    )
                
                fields[param_name] = (param_type, field_info)
            
            # Create the model
            model_name = f"{self.func.__name__}Schema"
            return create_model(model_name, **fields)
        
        except Exception as e:
            logger.error(f"Failed to generate even basic schema for tool '{self.name}': {e}")
            return None
    
    def _setup_retry_config(self) -> Dict[str, Any]:
        """Setup retry configuration using RetryManager."""
        # Handle None case for retry_on_exceptions
        retry_exceptions = self.retry_on_exceptions if self.retry_on_exceptions is not None else []
        
        return RetryManager.configure_retry(
            strategy=self.retry_strategy,
            max_retries=self.max_retries,
            retry_delay=self.retry_delay,
            backoff_factor=self.backoff_factor,
            retry_on_exceptions=retry_exceptions,
            max_retry_time=self.max_retry_time
        )
    
    def _infer_content_type(self) -> Optional[str]:
        """Infer content type from function return type annotation."""
        if not self.func:
            return None
            
        try:
            type_hints = get_type_hints(self.func)
            return_type = type_hints.get('return')
            
            if not return_type:
                return None
                
            # Extract type name from the annotation
            if hasattr(return_type, '__name__'):
                return return_type.__name__  # e.g., "dict", "str", "SearchWebResult"
            elif hasattr(return_type, '_name'):
                return return_type._name  # e.g., "List", "Dict" for generic types
            else:
                # Fallback for complex types
                type_str = str(return_type)
                # Extract the main type name for complex types like "List[Dict[str, Any]]"
                if hasattr(return_type, '__origin__'):
                    origin = getattr(return_type, '__origin__', None)
                    if hasattr(origin, '__name__'):
                        return origin.__name__
                return type_str
                
        except Exception as e:
            logger.debug(f"Failed to infer content type for tool '{self.name}': {e}")
            return None
    
    def validate_parameters(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Validate tool parameters using AISuite-style clean validation.
        
        Args:
            args: Dictionary of arguments to validate
            
        Returns:
            Dict of validated and parsed arguments
            
        Raises:
            ToolValidationError: If validation fails with LLM-friendly error message
        """
        if not self.args_schema:
            logger.warning(f"Tool '{self.name}' has no schema for validation")
            return args
        
        try:
            from .clean_validation import validate_parameters_clean
            
            return validate_parameters_clean(
                args=args,
                param_model=self.args_schema,
                tool_name=self.name
            )
            
        except Exception as validation_error:
            # Enhance error with context for LLM recovery
            from config.error_handling import enhance_tool_error_for_llm
            
            # Get available tools for suggestions (if we have access to agent)
            available_tools = getattr(self, '_available_tools', None)
            
            enhanced_error = enhance_tool_error_for_llm(
                error=validation_error,
                tool_name=self.name,
                inputs=args,
                execution_id=f"validate_{self.name}",
                available_tools=available_tools
            )
            
            logger.error(f"Parameter validation failed for tool '{self.name}'", extra={
                "tool_name": self.name,
                "provided_args": args,
                "error_type": type(validation_error).__name__,
                "error_message": str(validation_error)
            })
            
            raise enhanced_error
    
    def set_available_tools(self, available_tools: List[str]) -> None:
        """
        Set the list of available tools for error context.
        
        This is used by the error propagation system to suggest alternative tools.
        """
        self._available_tools = available_tools
    
    def get_parameter_info(self) -> Dict[str, Any]:
        """
        Get detailed information about tool parameters for debugging.
        
        Returns:
            Dictionary with parameter information including types, defaults, and requirements
        """
        if not self.args_schema:
            return {"error": "No schema available"}
        
        param_info = {}
        for name, field in self.args_schema.model_fields.items():
            param_info[name] = {
                "type": str(field.annotation) if hasattr(field, 'annotation') else "unknown",
                "required": field.is_required(),
                "default": field.default if not field.is_required() else None,
                "description": field.description or ""
            }
        
        return {
            "tool_name": self.name,
            "function_name": self.func.__name__ if self.func else "unknown",
            "parameters": param_info,
            "total_params": len(param_info),
            "required_params": sum(1 for info in param_info.values() if info["required"]),
            "retry_config": {
                "strategy": self.retry_strategy.value if self.retry_strategy else "none",
                "max_retries": self.max_retries,
                "retry_enabled": self._retry_config["retry_enabled"]
            },
            "security": {
                "secure_execution": self.secure_execution,
                "has_function_code": self.function_code is not None,
                "execution_timeout": self.execution_timeout
            }
        }
    
    def get_examples(self) -> List[Dict[str, Any]]:
        """Return examples of using this tool."""
        return self.examples
    
    def get_tool_definition(self) -> Dict[str, Any]:
        """
        Return the tool definition in OpenAI function calling format.
        
        This uses AISuite-style clean schema generation.
        """
        try:
            if self.args_schema:
                from .clean_validation import get_parameter_schema_clean
                
                parameters = get_parameter_schema_clean(self.args_schema)
            else:
                parameters = {
                    "type": "object",
                    "properties": {},
                    "required": []
                }
            
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description,
                    "parameters": parameters
                }
            }
        except Exception as e:
            logger.warning(f"Failed to generate tool definition for tool '{self.name}': {e}")
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description,
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "required": []
                    }
                }
            }
    
    @property
    def input_schema_openai(self) -> Dict[str, Any]:
        """Get OpenAI schema for compatibility."""
        tool_def = self.get_tool_definition()
        return tool_def["function"]["parameters"]
    
    def register_with_agent(self, agent) -> None:
        """Register this tool with an agent."""
        if hasattr(agent, 'register_tool'):
            agent.register_tool(self)
        elif hasattr(agent, 'register_executable'):
            agent.register_executable(self)
        else:
            raise ValueError(f"Agent does not support tool registration")
    
    async def run(
        self,
        input: str,
        stream: bool = True,
        verbose: bool = False,
        call_id: Optional[str] = None,
        parent_call_id: Optional[str] = None,
        root_call_id: Optional[str] = None,
        metadata: Optional[EventMetadata] = None,
        conversation_id: Optional[str] = None,
        message_id: Optional[str] = None,
        conversation_history: Optional[List[Dict[str, Any]]] = None,
        **kwargs
    ) -> AsyncGenerator[Event, None]:
        """
        Execute tool with enhanced metadata including content_type and icon_color.
        
        Overrides the base Executable.run() method to provide enhanced metadata
        that includes inferred content_type and explicit icon_color.
        """
        # Create enhanced metadata if not provided
        if metadata is None:
            metadata = EventMetadata(
                icon=self.icon,
                display_name=self.name,
                description=self.description,
                content_type=self.inferred_content_type,
                icon_color=self.icon_color
            )
        
        # Call the parent run method with enhanced metadata
        async for event in super().run(
            input=input,
            stream=stream,
            verbose=verbose,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            metadata=metadata,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history,
            **kwargs
        ):
            yield event
    
    def register_with_agents(self, agents: List) -> None:
        """Register this tool with multiple agents."""
        for agent in agents:
            self.register_with_agent(agent)
    
    @property
    def id(self) -> str:
        """Get the unique identifier for this tool."""
        return self._id
    
    @property
    def role(self) -> ExecutionType:
        """Tools have TOOL role."""
        return ExecutionType.TOOL
    
    async def _execute_with_retry(self, validated_args: Dict[str, Any], context: ExecutionContext) -> Any:
        """Execute the function with retry logic and security."""
        async def execute_function():
            # Use secure execution if configured and function code is available
            if self.secure_execution and self.function_code and self._secure_executor:
                return await self._execute_securely(validated_args, context)
            elif self.func:
                return await self._execute_function_directly(validated_args, context)
            else:
                raise ValueError("No function or function code available for execution")
        
        # Execute with retry if enabled
        if self._retry_config["retry_enabled"]:
            try:
                return await RetryManager.execute_with_retry(
                    execute_function,
                    self._retry_config
                )
            except Exception as e:
                # Enhance error with context for LLM recovery
                from config.error_handling import enhance_tool_error_for_llm, ToolExecutionError
                
                available_tools = getattr(self, '_available_tools', None)
                
                # Create or enhance the error
                if not isinstance(e, ToolExecutionError):
                    execution_error = ToolExecutionError(
                        message=str(e),
                        tool_name=self.name,
                        inputs=validated_args,
                        execution_id=f"execute_{self.name}",
                        is_retryable=False
                    )
                    execution_error.__cause__ = e
                else:
                    execution_error = e
                
                enhanced_error = enhance_tool_error_for_llm(
                    error=execution_error,
                    tool_name=self.name,
                    inputs=validated_args,
                    execution_id=f"execute_{self.name}",
                    available_tools=available_tools
                )
                
                logger.error(f"Tool '{self.name}' failed after retries", extra={
                    "tool_name": self.name,
                    "function_name": self.func.__name__ if self.func else "unknown",
                    "retry_attempts": self._retry_config.get("max_attempts", 1) - 1,
                    "retry_strategy": self.retry_strategy.value if self.retry_strategy else "none",
                    "error_type": type(e).__name__,
                    "error_message": str(e),
                    "secure_execution": self.secure_execution
                })
                
                raise enhanced_error
        else:
            return await execute_function()
    
    async def _execute_securely(self, validated_args: Dict[str, Any], context: ExecutionContext) -> Any:
        """Execute function code securely in sandbox."""
        if not self.function_code:
            raise ValueError("No function code available for secure execution")
        
        if not self._secure_executor:
            raise ValueError("No secure executor available for secure execution")
        
        # Extract function name from code
        function_name = self._extract_function_name(self.function_code)
        
        # Convert args to tuple and kwargs
        args = tuple()
        kwargs = validated_args
        
        # Execute in thread pool to avoid blocking
        loop = asyncio.get_event_loop()
        
        def execute_sync():
            # Type assertion - we've already checked these are not None above
            assert self._secure_executor is not None
            assert self.function_code is not None
            # Prepare LLM proxy if tool declares llm_usage
            injected_globals = {}
            try:
                if self.llm_usage and isinstance(self.llm_usage, dict) and self.llm_usage.get('enabled'):
                    # Lightweight inline proxy that signals the caller to route via backend llm_service
                    class _LLMProxy:
                        def __init__(self, usage: dict):
                            self._usage = usage
                        def chat(self, messages, model=None, temperature=None, response_format=None):
                            # This function is a placeholder within RestrictedPython; it cannot actually
                            # reach network. It raises a clear error guiding users on how to call LLM.
                            raise RuntimeError(
                                "LLM usage is configured for this tool. Use server-side LLM bridging: "
                                "return {'__llm_call__': True, 'messages': messages, 'model': model, "
                                "'temperature': temperature, 'response_format': response_format}"
                            )
                    injected_globals['llm'] = _LLMProxy(self.llm_usage)
            except Exception:
                pass
            return self._secure_executor.execute_securely(
                self.function_code,
                function_name,
                args,
                kwargs,
                injected_globals
            )
        
        # Execute in thread pool with proper cleanup
        executor_task = None
        try:
            executor_task = loop.run_in_executor(None, execute_sync)
            result = await asyncio.wait_for(
                executor_task,
                timeout=self.execution_timeout
            )
            
            if not result.success:
                raise RuntimeError(f"Secure execution failed: {result.error}")
            
            logger.debug(f"Tool '{self.name}' executed securely in {result.execution_time:.3f}s")
            resolved = result.result
            # Handle LLM directive returned from sandbox
            if isinstance(resolved, dict) and resolved.get('__llm_call__'):
                resolved = await self._perform_llm_call_from_directive(resolved)
            return resolved
            
        except asyncio.TimeoutError:
            # Cancel the executor task to prevent thread leaks
            if executor_task and not executor_task.done():
                executor_task.cancel()
            raise RuntimeError(f"Tool execution timed out after {self.execution_timeout} seconds")
        finally:
            # Ensure task is cleaned up
            if executor_task and not executor_task.done():
                executor_task.cancel()
    
    async def _execute_function_directly(self, validated_args: Dict[str, Any], context: ExecutionContext) -> Any:
        """Execute function directly (non-secure)."""
        if not self.func:
            raise ValueError("No function available for direct execution")
        
        # Check function signature to see if it accepts parameters
        sig = inspect.signature(self.func)
        params = [p for p in sig.parameters.values() if p.name not in ('self', 'cls')]
        
        # Execute function
        if self._is_async:
            if len(params) == 0:
                return await self.func()
            else:
                return await self.func(**validated_args)
        else:
            if len(params) == 0:
                return self.func()
            else:
                return self.func(**validated_args)

    async def _perform_llm_call_from_directive(self, directive: Dict[str, Any]) -> Any:
        """Bridge an LLM call requested by sandboxed tool code via llm proxy directive."""
        try:
            llm_service = ServiceRegistry.get('llm_service')
        except Exception as e:
            raise RuntimeError(f"LLM service unavailable: {e}")

        messages = directive.get('messages') or []
        # Prefer directive params, then tool's configured llm_usage, then defaults
        model = directive.get('model') or (self.llm_usage or {}).get('model') or 'openai/gpt-4o'
        temperature = directive.get('temperature')
        if temperature is None:
            temperature = (self.llm_usage or {}).get('temperature', 0.3)
        response_format = directive.get('response_format') or (self.llm_usage or {}).get('response_format')
        tools = directive.get('tools')
        tool_choice = directive.get('tool_choice')
        system_prompt = directive.get('system_prompt') or (self.llm_usage or {}).get('system_prompt')

        chat_messages = []
        if system_prompt:
            chat_messages.append({"role": "system", "content": system_prompt})
        # Ensure messages is a list of dicts
        if isinstance(messages, list):
            chat_messages.extend(messages)

        try:
            response = await llm_service.create_chat_completion(
                messages=chat_messages,
                model=model,
                temperature=temperature,
                response_format=response_format,
                tools=tools,
                tool_choice=tool_choice,
                stream=False
            )
        except Exception as e:
            raise RuntimeError(f"LLM call failed: {e}")

        # Extract content robustly
        content = None
        try:
            if hasattr(response, 'choices'):
                choice0 = response.choices[0]
                if hasattr(choice0, 'message') and hasattr(choice0.message, 'content'):
                    content = choice0.message.content
                elif hasattr(choice0, 'delta') and hasattr(choice0.delta, 'content'):
                    content = choice0.delta.content
            elif isinstance(response, dict):
                choices = response.get('choices') or []
                if choices:
                    msg = choices[0].get('message') or {}
                    content = msg.get('content')
        except Exception:
            content = None
        if content is None and isinstance(response, str):
            content = response

        # Fallback to raw response
        return content if content is not None else response
    
    def _extract_function_name(self, code: str) -> str:
        """Extract function name from code."""
        try:
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef):
                    return node.name
            raise ValueError("No function definition found in code")
        except Exception as e:
            raise ValueError(f"Failed to extract function name: {e}")
    
    async def _handle_approval_requirement(self, validated_args: Dict[str, Any], context: ExecutionContext) -> None:
        """
        Handle human approval requirement for tool execution.
        
        This method creates an approval request and waits for human response.
        It supports bypass mechanisms for non-interactive environments.
        
        Args:
            validated_args: Validated tool arguments
            context: Execution context
            
        Raises:
            RuntimeError: If approval is denied or times out
        """
        from ..services.approval_manager import get_approval_manager
        from ..models.approval_models import ApprovalRequest, ApprovalContext
        from ..models.executable import EventType
        
        # Create approval context
        approval_context = ApprovalContext(
            conversation_id=context.conversation_id,
            user_id=getattr(context, 'user_id', None),
            agent_name=getattr(context, 'agent_name', None),
            session_id=getattr(context, 'session_id', None),
            environment=getattr(context, 'environment', None),
            risk_level=self._assess_risk_level(validated_args),
            force_bypass=getattr(context, 'force_bypass', False),
            bypass_interactive_check=getattr(context, 'bypass_interactive_check', False)
        )
        
        # Respect global approval mode: do NOT bypass when enforcing
        try:
            from ..services.approval_manager import get_approval_manager as _get_mgr
            _mgr = _get_mgr()
            enforcing = getattr(_mgr, "approval_mode", "enforce") == "enforce"
        except Exception:
            enforcing = True
        
        # Check if approval should be bypassed only when not enforcing
        if not enforcing and approval_context.should_bypass_approval():
            logger.info(f"Bypassing approval for tool {self.name} due to context settings")
            return
        
        # Create approval request
        approval_request = ApprovalRequest(
            tool_id=self.id,
            tool_name=self.name,
            arguments=validated_args,
            context={
                "conversation_id": context.conversation_id,
                "user_id": getattr(context, 'user_id', None),
                "agent_name": getattr(context, 'agent_name', None),
                "call_id": context.call_id,
                "environment": getattr(context, 'environment', None)
            },
            timeout=self.approval_config.timeout,
            conversation_id=context.conversation_id,
            call_id=context.call_id
        )
        
        # Get approval manager
        approval_manager = get_approval_manager()
        
        # Request approval and wait for response
        logger.info(f"Requesting approval for tool {self.name} with arguments: {validated_args}")
        
        response = await approval_manager.request_approval(approval_request, approval_context)
        
        # Handle the response
        if response.status == "approved":
            logger.info(f"Tool {self.name} execution approved by {response.approver}")
        elif response.status == "bypassed":
            logger.info(f"Tool {self.name} execution bypassed")
        elif response.status == "denied":
            error_msg = f"Tool {self.name} execution denied by {response.approver}"
            logger.warning(error_msg)
            raise RuntimeError(error_msg)
        elif response.status == "timeout":
            error_msg = f"Tool {self.name} approval request timed out after {self.approval_config.timeout} seconds"
            logger.warning(error_msg)
            raise RuntimeError(error_msg)
        else:
            error_msg = f"Tool {self.name} received unexpected approval response: {response.status}"
            logger.error(error_msg)
            raise RuntimeError(error_msg)
    
    def _assess_risk_level(self, validated_args: Dict[str, Any]) -> str:
        """
        Assess the risk level of tool execution based on arguments.
        
        This is a basic implementation that can be extended with more sophisticated
        risk assessment logic.
        
        Args:
            validated_args: Tool arguments
            
        Returns:
            Risk level: "low", "medium", or "high"
        """
        # Basic risk assessment
        high_risk_keywords = ["delete", "remove", "drop", "destroy", "kill", "terminate"]
        medium_risk_keywords = ["update", "modify", "change", "alter", "send", "post", "put"]
        
        # Check tool name and arguments for risk keywords
        tool_text = f"{self.name} {self.description} {json.dumps(validated_args)}".lower()
        
        for keyword in high_risk_keywords:
            if keyword in tool_text:
                return "high"
        
        for keyword in medium_risk_keywords:
            if keyword in tool_text:
                return "medium"
        
        return "low"
    
    def requires_approval(self) -> bool:
        """Check if this tool requires approval."""
        return self.approval_config is not None and self.approval_config.enabled
    
    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        """
        Execute the wrapped function using Executable protocol.
        
        Args:
            input: Input string (will be parsed as JSON if needed)
            context: Execution context
            **kwargs: Additional parameters (e.g., model_override, temperature_override) - ignored for tools
            
        Yields:
            Event.delta with progress updates and final result
        """
        # Parse input
        if isinstance(input, str):
            try:
                args = json.loads(input)
            except json.JSONDecodeError as e:
                logger.debug(f"Tool '{self.name}' received non-JSON string input, treating as plain text: {e}")
                args = {"input": input}
        elif isinstance(input, dict):
            args = input
        else:
            logger.debug(f"Tool '{self.name}' received non-dict input, wrapping in input field")
            args = {"input": input}
        
        # Check if we have function or function code
        has_params = False
        if self.func:
            sig = inspect.signature(self.func)
            params = [p for p in sig.parameters.values() if p.name not in ('self', 'cls')]
            has_params = len(params) > 0
        
        # Validate parameters against schema if available
        if has_params and self.args_schema:
            try:
                validated_args = self.validate_parameters(args)
                logger.debug(f"Tool '{self.name}' parameters validated successfully")
            except ValueError as validation_error:
                logger.error(f"Tool '{self.name}' parameter validation failed: {validation_error}")
                raise validation_error
        else:
            # No parameters expected or no schema available
            validated_args = args
        
        # Handle approval requirement if configured
        if self.approval_config and self.approval_config.enabled:
            # Pre-register approval for pending list and emit event with real id
            request_id = None
            try:
                from ..services.approval_manager import get_approval_manager
                from ..models.approval_models import ApprovalRequest, ApprovalContext
                mgr = get_approval_manager()
                timeout = getattr(self.approval_config, 'timeout', 300)
                approval_context = ApprovalContext(
                    conversation_id=context.conversation_id,
                    user_id=getattr(context, 'user_id', None),
                    agent_name=getattr(context, 'agent_name', None),
                    session_id=getattr(context, 'session_id', None),
                    environment=getattr(context, 'environment', None),
                    risk_level=self._assess_risk_level(validated_args),
                    force_bypass=getattr(context, 'force_bypass', False),
                    bypass_interactive_check=getattr(context, 'bypass_interactive_check', False)
                )
                approval_request = ApprovalRequest(
                    tool_id=self.id,
                    tool_name=self.name,
                    arguments=validated_args,
                    context={
                        "conversation_id": context.conversation_id,
                        "user_id": getattr(context, 'user_id', None),
                        "agent_name": getattr(context, 'agent_name', None),
                        "call_id": context.call_id,
                        "environment": getattr(context, 'environment', None)
                    },
                    timeout=timeout,
                    conversation_id=context.conversation_id,
                    call_id=context.call_id
                )
                import asyncio as _asyncio
                mgr.pending_approvals[approval_request.id] = approval_request
                mgr.approval_futures[approval_request.id] = _asyncio.Future()
                mgr.timeout_tasks[approval_request.id] = _asyncio.create_task(mgr._handle_timeout(approval_request.id, timeout))
                request_id = approval_request.id
                yield Event(
                    type=EventType.APPROVAL_REQUIRED,
                    call_id=context.call_id,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    content={
                        "id": approval_request.id,
                        "tool_id": getattr(self, 'id', None),
                        "tool_name": self.name,
                        "arguments": validated_args,
                        "timeout": timeout,
                        "conversation_id": context.conversation_id,
                        "call_id": context.call_id,
                    },
                    metadata=EventMetadata(
                        icon=self.icon or getattr(self, '_default_icon', None),
                        display_name=f"{self.name}",
                        description="Waiting for approval…",
                        content_type="approval"
                    )
                )
            except Exception:
                try:
                    yield Event(
                        type=EventType.APPROVAL_REQUIRED,
                        call_id=context.call_id,
                        parent_call_id=context.parent_call_id,
                        root_call_id=context.root_call_id,
                        content={
                            "id": context.call_id,
                            "tool_id": getattr(self, 'id', None),
                            "tool_name": self.name,
                            "arguments": validated_args,
                            "timeout": getattr(self.approval_config, 'timeout', 300),
                            "conversation_id": context.conversation_id,
                            "call_id": context.call_id,
                        },
                        metadata=EventMetadata(
                            icon=self.icon or getattr(self, '_default_icon', None),
                            display_name=f"{self.name}",
                            description="Waiting for approval…",
                            content_type="approval"
                        )
                    )
                except Exception:
                    pass

            # Wait for approval decision using the same request id so the UI's response resolves this wait
            try:
                if request_id:
                    # Await the existing future to avoid creating a duplicate request
                    response = await mgr.wait_for_response(request_id)
                    if response.status == "approved" or response.status == "bypassed":
                        logger.info(f"Approval {response.status} for tool '{self.name}' (request {request_id})")
                    elif response.status == "denied":
                        # Emit explicit denial event and gracefully skip execution
                        try:
                            yield Event(
                                type=EventType.APPROVAL_DENIED,
                                call_id=context.call_id,
                                parent_call_id=context.parent_call_id,
                                root_call_id=context.root_call_id,
                                content={
                                    "id": request_id,
                                    "tool_id": getattr(self, 'id', None),
                                    "tool_name": self.name,
                                    "status": "denied",
                                    "approver": response.approver,
                                },
                                metadata=EventMetadata(
                                    icon=self.icon or getattr(self, '_default_icon', None),
                                    display_name=f"{self.name}",
                                    description="Approval denied",
                                    content_type="approval"
                                )
                            )
                        except Exception:
                            pass
                        # Stop tool execution after denial (no error)
                        return
                    else:
                        # Treat timeout and any unexpected status as failure
                        error_msg = f"Tool {self.name} approval request {response.status}"
                        logger.warning(error_msg)
                        raise RuntimeError(error_msg)
                else:
                    # Fallback to legacy path
                    await self._handle_approval_requirement(validated_args, context)
            except Exception:
                # Re-raise to propagate denial/timeout
                raise

            # Emit approval result event
            try:
                # If we reach here, approval was granted or bypassed
                yield Event(
                    type=EventType.APPROVAL_APPROVED,
                    call_id=context.call_id,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    content={
                        "id": context.call_id,
                        "tool_id": getattr(self, 'id', None),
                        "tool_name": self.name,
                        "status": "approved"
                    },
                    metadata=EventMetadata(
                        icon=self.icon or getattr(self, '_default_icon', None),
                        display_name=f"{self.name}",
                        description="Approval granted",
                        content_type="approval"
                    )
                )
            except Exception:
                pass
        
        # Execute function with retry logic and security
        try:
            result = await self._execute_with_retry(validated_args, context)
        except Exception as e:
            logger.error(f"Tool '{self.name}' execution failed: {e}")
            # Re-raise the exception to let the caller handle it
            raise

        final_content = None
        # If the wrapped function returned an async generator, stream it
        if inspect.isasyncgen(result):
            string_chunks = []
            final_object = None
            async for chunk in result:
                # If the chunk is already an Event, forward it verbatim after re-parenting ids
                if isinstance(chunk, Event):
                    chunk.parent_call_id = context.call_id
                    chunk.root_call_id = context.root_call_id
                    yield chunk
                else:
                    # Legacy path – wrap raw content in a delta event
                    if isinstance(chunk, (dict, list)):
                        final_object = chunk  # Store the final object
                    else:
                        string_chunks.append(str(chunk))
                        
                    yield Event.delta(
                        call_id=context.call_id,
                        content=chunk,
                        parent_call_id=context.parent_call_id,
                        root_call_id=context.root_call_id,
                        metadata=context.metadata,
                    )
            
            # Use final object if we have one, otherwise concatenate strings
            if final_object is not None:
                final_content = final_object
            elif string_chunks:
                final_content = "".join(string_chunks)
            else:
                final_content = ""
        else:
            # Single result
            final_content = result

        # For non-streaming tools, yield the result as a single delta
        # Streaming tools already yielded their chunks above
        if not inspect.isasyncgen(result):
            yield Event.delta(
                call_id=context.call_id,
                content=final_content,
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata
            )
    
    def to_dict(self) -> Dict[str, Any]:
        """
        Convert tool to dictionary with metadata.
        
        Returns:
            Dictionary with tool information including parameters and configuration
        """
        base_dict = super().to_dict()
        
        # Get parameter schema information
        parameters = {}
        try:
            if self.args_schema:
                schema = self.args_schema.model_json_schema()
                parameters = {
                    "type": "object",
                    "properties": schema.get("properties", {}),
                    "required": schema.get("required", [])
                }
        except Exception:
            parameters = {}
        
        # Get examples safely
        examples = []
        try:
            examples = self.get_examples()
        except Exception:
            examples = []
        
        return {
            **base_dict,
            "id": self.id,
            "parameters": parameters,
            "group": getattr(self, 'group', None),
            "tags": getattr(self, 'tags', []),
            "examples": examples,
            "secure_execution": getattr(self, 'secure_execution', False),
            "execution_timeout": getattr(self, 'execution_timeout', 10.0),
            "retry_strategy": getattr(self, 'retry_strategy', None),
            "max_retries": getattr(self, 'max_retries', 3)
        }


# Backward compatibility alias
BaseTool = Tool


# Utility functions for secure tool registration
def create_secure_tool_from_code(
    name: str,
    description: str,
    function_code: str,
    **kwargs
) -> Tool:
    """
    Create a secure tool from function code.
    
    Args:
        name: Tool name
        description: Tool description
        function_code: Python function code
        **kwargs: Additional tool options
        
    Returns:
        Tool instance with secure execution enabled
    """
    return Tool(
        name=name,
        description=description,
        function_code=function_code,
        secure_execution=True,
        **kwargs
    )


def extract_function_securely(code: str, function_name: Optional[str] = None) -> Callable:
    """
    Extract a function from code for tool registration.
    
    This is used by the tool registration endpoint to safely extract functions
    from user-provided code.
    
    Args:
        code: Python code containing function definition
        function_name: Optional specific function name to extract
        
    Returns:
        Callable function that can be used with Tool
    """
    # Parse the code to find function definitions
    try:
        tree = ast.parse(code)
        functions = []
        
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                functions.append(node.name)
        
        if not functions:
            raise ValueError("No function definition found in provided code")
        
        # If specific function name is provided, use it
        if function_name:
            if function_name not in functions:
                raise ValueError(f"Function '{function_name}' not found in code")
            target_function = function_name
        else:
            # Use the first function found
            target_function = functions[0]
        
        # Create a wrapper function that will be used with secure execution
        def secure_function_wrapper(*args, **kwargs):
            """Wrapper function - actual execution will be handled by Tool's secure execution."""
            # This function is just a placeholder - the actual execution
            # will be handled by the Tool's secure execution system
            raise NotImplementedError("This function should be executed via Tool's secure execution")
        
        # Set function metadata
        secure_function_wrapper.__name__ = target_function
        secure_function_wrapper.__doc__ = f"Secure wrapper for {target_function} function"
        
        return secure_function_wrapper
        
    except SyntaxError as e:
        raise ValueError(f"Invalid Python syntax in function code: {e}")
    except Exception as e:
        raise ValueError(f"Failed to extract function from code: {e}")
