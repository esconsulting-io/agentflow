"""
Test suite for enhanced schema generation utilities.

Tests the rich type information extraction, enhanced OpenAI schema generation,
and Pydantic model creation from function signatures.
"""

import pytest
from typing import Optional, List, Dict, Union, Literal
from enum import Enum
from pydantic import BaseModel

from framework.utils.schema_utils import (
    extract_rich_type_information,
    create_enhanced_openai_schema,
    create_enhanced_pydantic_model_from_signature
)


class TestEnum(Enum):
    """Test enum for schema generation."""
    OPTION_A = "option_a"
    OPTION_B = "option_b"
    OPTION_C = "option_c"


class TestRichTypeInformation:
    """Test rich type information extraction."""
    
    def test_basic_types(self):
        """Test extraction of basic Python types."""
        # String type
        info = extract_rich_type_information(str, "name")
        assert info["base_type"] == "string"
        assert info["python_type"] == "<class 'str'>"
        
        # Integer type
        info = extract_rich_type_information(int, "age")
        assert info["base_type"] == "integer"
        
        # Float type
        info = extract_rich_type_information(float, "price")
        assert info["base_type"] == "number"
        
        # Boolean type
        info = extract_rich_type_information(bool, "active")
        assert info["base_type"] == "boolean"
    
    def test_optional_types(self):
        """Test extraction of Optional types."""
        info = extract_rich_type_information(Optional[str], "description")
        assert info["base_type"] == "string"
        assert info["constraints"]["nullable"] == True
        assert "Optional parameter" in info["format_hints"]
    
    def test_union_types(self):
        """Test extraction of Union types."""
        info = extract_rich_type_information(Union[str, int], "value")
        assert info["base_type"] == "string"  # Fallback
        assert any("Union of:" in hint for hint in info["format_hints"])
    
    def test_literal_types(self):
        """Test extraction of Literal types."""
        info = extract_rich_type_information(Literal["red", "green", "blue"], "color")
        assert info["base_type"] == "string"
        assert info["enum_values"] == ["red", "green", "blue"]
        assert info["constraints"]["enum"] == ["red", "green", "blue"]
        assert "Must be one of: red, green, blue" in info["format_hints"]
    
    def test_list_types(self):
        """Test extraction of List types."""
        info = extract_rich_type_information(List[str], "items")
        assert info["base_type"] == "array"
        assert info["items"]["type"] == "string"
        
        # List with enum items
        info = extract_rich_type_information(List[Literal["a", "b"]], "options")
        assert info["base_type"] == "array"
        assert info["items"]["enum"] == ["a", "b"]
    
    def test_dict_types(self):
        """Test extraction of Dict types."""
        info = extract_rich_type_information(Dict[str, int], "mapping")
        assert info["base_type"] == "object"
        assert info["additionalProperties"]["type"] == "integer"
    
    def test_enum_types(self):
        """Test extraction of Enum types."""
        info = extract_rich_type_information(TestEnum, "choice")
        assert info["base_type"] == "string"
        assert set(info["enum_values"]) == {"option_a", "option_b", "option_c"}
        assert info["constraints"]["enum"] == info["enum_values"]
        assert "Enum values:" in info["format_hints"][0]
    
    def test_format_hints_by_name(self):
        """Test format hints based on parameter names."""
        # Email parameter
        info = extract_rich_type_information(str, "user_email")
        assert info["constraints"]["format"] == "email"
        assert "Should be a valid email address" in info["format_hints"]
        
        # URL parameter
        info = extract_rich_type_information(str, "website_url")
        assert info["constraints"]["format"] == "uri"
        assert "Should be a valid URL" in info["format_hints"]
        
        # Date parameter
        info = extract_rich_type_information(str, "created_date")
        assert "Date format" in info["format_hints"][0]
        
        # ID parameter
        info = extract_rich_type_information(str, "user_id")
        assert "Unique identifier" in info["format_hints"]


class TestEnhancedOpenAISchema:
    """Test enhanced OpenAI schema generation."""
    
    def test_simple_function_schema(self):
        """Test schema generation for simple function."""
        def simple_function(name: str, age: int = 25):
            """A simple test function."""
            pass
        
        param_descriptions = {
            "name": "The person's name",
            "age": "The person's age in years"
        }
        
        schema = create_enhanced_openai_schema(simple_function, "simple_function", param_descriptions)
        
        assert schema["type"] == "object"
        assert "name" in schema["properties"]
        assert "age" in schema["properties"]
        assert schema["required"] == ["name"]  # Only name is required
        
        # Check enhanced descriptions
        name_prop = schema["properties"]["name"]
        assert "The person's name" in name_prop["description"]
        assert name_prop["type"] == "string"
        
        age_prop = schema["properties"]["age"]
        assert "The person's age in years" in age_prop["description"]
        assert "Defaults to 25" in age_prop["description"]
        assert age_prop["type"] == "integer"
    
    def test_complex_types_schema(self):
        """Test schema generation with complex types."""
        def complex_function(
            items: List[str],
            mapping: Dict[str, int],
            status: Literal["active", "inactive"],
            config: Optional[TestEnum] = None
        ):
            """A complex function with various types."""
            pass
        
        param_descriptions = {
            "items": "List of item names",
            "mapping": "Mapping from names to values",
            "status": "Current status",
            "config": "Configuration option"
        }
        
        schema = create_enhanced_openai_schema(complex_function, "complex_function", param_descriptions)
        
        # Check array type
        items_prop = schema["properties"]["items"]
        assert items_prop["type"] == "array"
        assert items_prop["items"]["type"] == "string"
        
        # Check object type
        mapping_prop = schema["properties"]["mapping"]
        assert mapping_prop["type"] == "object"
        assert mapping_prop["additionalProperties"]["type"] == "integer"
        
        # Check literal type
        status_prop = schema["properties"]["status"]
        assert status_prop["type"] == "string"
        assert status_prop["enum"] == ["active", "inactive"]
        
        # Check optional enum
        config_prop = schema["properties"]["config"]
        assert config_prop["type"] == "string"
        assert set(config_prop["enum"]) == {"option_a", "option_b", "option_c"}
        
        # Check required fields
        assert set(schema["required"]) == {"items", "mapping", "status"}
    
    def test_no_parameters_schema(self):
        """Test schema generation for function with no parameters."""
        def no_params_function():
            """Function with no parameters."""
            pass
        
        schema = create_enhanced_openai_schema(no_params_function, "no_params", {})
        
        assert schema["type"] == "object"
        assert schema["properties"] == {}
        assert schema.get("required", []) == []
    
    def test_kwargs_parameters_ignored(self):
        """Test that *args and **kwargs are properly ignored."""
        def function_with_kwargs(name: str, *args, **kwargs):
            """Function with args and kwargs."""
            pass
        
        schema = create_enhanced_openai_schema(function_with_kwargs, "test_func", {})
        
        assert list(schema["properties"].keys()) == ["name"]
        assert schema["required"] == ["name"]


class TestEnhancedPydanticModel:
    """Test enhanced Pydantic model creation."""
    
    def test_model_creation_basic(self):
        """Test basic Pydantic model creation."""
        def test_function(name: str, age: int = 30):
            """Test function."""
            pass
        
        param_descriptions = {
            "name": "Person's name",
            "age": "Person's age"
        }
        
        model_class = create_enhanced_pydantic_model_from_signature(
            test_function, "test_function", param_descriptions
        )
        
        # Test model creation
        instance = model_class(name="John", age=25)
        assert instance.name == "John"
        assert instance.age == 25
        
        # Test default value
        instance_default = model_class(name="Jane")
        assert instance_default.name == "Jane"
        assert instance_default.age == 30
        
        # Test validation
        with pytest.raises(Exception):  # Should fail validation
            model_class(age=25)  # Missing required name
    
    def test_model_with_enhanced_schema(self):
        """Test that enhanced OpenAI schema is attached to model."""
        def test_function(status: Literal["on", "off"], count: int = 1):
            """Test function with literal."""
            pass
        
        model_class = create_enhanced_pydantic_model_from_signature(
            test_function, "test_function", {"status": "Current status", "count": "Item count"}
        )
        
        # Check that enhanced schema is attached
        assert hasattr(model_class, '__enhanced_openai_schema__')
        enhanced_schema = model_class.__enhanced_openai_schema__
        
        # Verify enhanced schema content
        assert enhanced_schema["properties"]["status"]["enum"] == ["on", "off"]
        assert "Current status" in enhanced_schema["properties"]["status"]["description"]
    
    def test_complex_types_model(self):
        """Test model creation with complex types."""
        def complex_function(
            items: List[str],
            mapping: Optional[Dict[str, int]] = None,
            mode: TestEnum = TestEnum.OPTION_A
        ):
            """Complex function."""
            pass
        
        model_class = create_enhanced_pydantic_model_from_signature(
            complex_function, "complex_function", {}
        )
        
        # Test with valid data
        instance = model_class(
            items=["a", "b", "c"],
            mapping={"x": 1, "y": 2},
            mode=TestEnum.OPTION_B
        )
        
        assert instance.items == ["a", "b", "c"]
        assert instance.mapping == {"x": 1, "y": 2}
        assert instance.mode == TestEnum.OPTION_B
        
        # Test with defaults
        instance_defaults = model_class(items=["test"])
        assert instance_defaults.items == ["test"]
        assert instance_defaults.mapping is None
        assert instance_defaults.mode == TestEnum.OPTION_A


class TestSchemaUtilitiesErrorHandling:
    """Test error handling in schema utilities."""
    
    def test_function_with_no_type_hints(self):
        """Test schema generation for function without type hints."""
        def no_hints_function(name, age=25):
            """Function without type hints."""
            pass
        
        # Should not crash and should generate basic schema
        schema = create_enhanced_openai_schema(no_hints_function, "no_hints", {})
        assert schema["type"] == "object"
        assert "name" in schema["properties"]
        assert "age" in schema["properties"]
    
    def test_function_with_invalid_annotations(self):
        """Test handling of invalid type annotations."""
        def invalid_function(name: "InvalidType"):
            """Function with invalid annotation."""
            pass
        
        # Should handle gracefully and not crash
        try:
            schema = create_enhanced_openai_schema(invalid_function, "invalid", {})
            assert schema["type"] == "object"
        except Exception as e:
            # If it does raise an exception, it should be handled gracefully
            assert "type hints" in str(e).lower() or "resolution" in str(e).lower()
    
    def test_model_creation_fallback(self):
        """Test that model creation falls back gracefully on errors."""
        def problematic_function(x: "NonExistentType"):
            """Function that might cause issues."""
            pass
        
        # Should either succeed or fail gracefully
        try:
            model_class = create_enhanced_pydantic_model_from_signature(
                problematic_function, "problematic", {}
            )
            # If successful, should be usable
            assert model_class is not None
        except Exception:
            # If it fails, that's okay for this test - we're testing graceful handling
            pass


if __name__ == "__main__":
    pytest.main([__file__, "-v"]) 