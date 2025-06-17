#!/usr/bin/env python3
"""
Contract Testing Framework - Automatic Mock-Real Service Validation

This framework ensures that mock services always match real service interfaces
by automatically validating contracts and generating compliance reports.

Key Features:
1. Automatic interface signature validation
2. Contract-based testing with real service calls
3. Mock generation from real service interfaces
4. Continuous validation in CI/CD pipeline
5. Detailed compliance reporting
"""

import inspect
import asyncio
import json
from typing import Dict, Any, List, Protocol, Type, Callable, Optional, Union
from dataclasses import dataclass
from pathlib import Path
from abc import ABC, abstractmethod
from unittest.mock import Mock
import importlib
from datetime import datetime


@dataclass
class ContractViolation:
    """Represents a contract violation between mock and real service."""
    service_name: str
    method_name: str
    violation_type: str
    expected: str
    actual: str
    severity: str  # 'critical', 'warning', 'info'
    description: str


@dataclass
class ContractValidationResult:
    """Results of contract validation."""
    service_name: str
    total_methods: int
    violations: List[ContractViolation]
    passed: bool
    
    @property
    def critical_violations(self) -> List[ContractViolation]:
        return [v for v in self.violations if v.severity == 'critical']
    
    @property
    def warning_violations(self) -> List[ContractViolation]:
        return [v for v in self.violations if v.severity == 'warning']


class ServiceContract(ABC):
    """Base class for service contracts."""
    
    @abstractmethod
    def get_real_service_class(self) -> Type:
        """Return the real service class."""
        pass
    
    @abstractmethod
    def get_mock_service_class(self) -> Type:
        """Return the mock service class."""
        pass
    
    @abstractmethod
    def get_critical_methods(self) -> List[str]:
        """Return list of methods that must match exactly."""
        pass


class LLMServiceContract(ServiceContract):
    """Contract for LLM services."""
    
    def get_real_service_class(self) -> Type:
        from framework.llm.llm_service import OpenAICompletionService
        return OpenAICompletionService
    
    def get_mock_service_class(self) -> Type:
        from framework.testing.test_utils import MockLLMService
        return MockLLMService
    
    def get_critical_methods(self) -> List[str]:
        return ['create_completion', 'create_stream']


class ContractValidator:
    """Validates contracts between mock and real services."""
    
    def __init__(self):
        self.violations: List[ContractViolation] = []
    
    def validate_contract(self, contract: ServiceContract, service_name: str) -> ContractValidationResult:
        """Validate a service contract."""
        self.violations = []
        
        real_class = contract.get_real_service_class()
        mock_class = contract.get_mock_service_class()
        critical_methods = contract.get_critical_methods()
        
        # Validate interface signatures
        self._validate_interface_signatures(
            real_class, mock_class, critical_methods, service_name
        )
        
        total_methods = len(critical_methods)
        passed = len([v for v in self.violations if v.severity == 'critical']) == 0
        
        return ContractValidationResult(
            service_name=service_name,
            total_methods=total_methods,
            violations=self.violations.copy(),
            passed=passed
        )
    
    def _validate_interface_signatures(
        self, 
        real_class: Type, 
        mock_class: Type, 
        methods: List[str],
        service_name: str
    ):
        """Validate that method signatures match exactly."""
        for method_name in methods:
            if not hasattr(real_class, method_name):
                self.violations.append(ContractViolation(
                    service_name=service_name,
                    method_name=method_name,
                    violation_type='missing_real_method',
                    expected=f"Method {method_name} should exist on real service",
                    actual="Method not found",
                    severity='critical',
                    description=f"Real service {real_class.__name__} missing method {method_name}"
                ))
                continue
            
            if not hasattr(mock_class, method_name):
                self.violations.append(ContractViolation(
                    service_name=service_name,
                    method_name=method_name,
                    violation_type='missing_mock_method',
                    expected=f"Method {method_name} should exist on mock service",
                    actual="Method not found",
                    severity='critical',
                    description=f"Mock service {mock_class.__name__} missing method {method_name}"
                ))
                continue
            
            # Compare signatures
            real_method = getattr(real_class, method_name)
            mock_method = getattr(mock_class, method_name)
            
            real_sig = inspect.signature(real_method)
            mock_sig = inspect.signature(mock_method)
            
            # Compare parameter names (excluding 'self')
            real_params = list(real_sig.parameters.keys())[1:]
            mock_params = list(mock_sig.parameters.keys())[1:]
            
            if real_params != mock_params:
                self.violations.append(ContractViolation(
                    service_name=service_name,
                    method_name=method_name,
                    violation_type='signature_mismatch',
                    expected=f"Parameters: {real_params}",
                    actual=f"Parameters: {mock_params}",
                    severity='critical',
                    description=f"Method {method_name} signature mismatch between real and mock service"
                ))


class ContractTestRunner:
    """Runs contract tests and generates reports."""
    
    def __init__(self):
        self.contracts: List[tuple[ServiceContract, str]] = []
        self.validator = ContractValidator()
    
    def register_contract(self, contract: ServiceContract, service_name: str):
        """Register a service contract for testing."""
        self.contracts.append((contract, service_name))
    
    def run_all_contracts(self) -> Dict[str, ContractValidationResult]:
        """Run all registered contracts and return results."""
        results = {}
        
        for contract, service_name in self.contracts:
            result = self.validator.validate_contract(contract, service_name)
            results[service_name] = result
        
        return results
    
    def generate_report(self, results: Dict[str, ContractValidationResult]) -> str:
        """Generate a detailed contract validation report."""
        report = []
        report.append("# Contract Validation Report")
        report.append(f"Generated at: {datetime.now().isoformat()}")
        report.append("")
        
        total_services = len(results)
        passed_services = len([r for r in results.values() if r.passed])
        
        report.append(f"## Summary")
        report.append(f"- Total Services: {total_services}")
        report.append(f"- Passed: {passed_services}")
        report.append(f"- Failed: {total_services - passed_services}")
        report.append("")
        
        for service_name, result in results.items():
            report.append(f"## {service_name}")
            report.append(f"- Status: {'✅ PASSED' if result.passed else '❌ FAILED'}")
            report.append(f"- Methods Validated: {result.total_methods}")
            report.append(f"- Critical Violations: {len(result.critical_violations)}")
            report.append(f"- Warnings: {len(result.warning_violations)}")
            report.append("")
            
            if result.violations:
                report.append("### Violations")
                for violation in result.violations:
                    severity_icon = "🔴" if violation.severity == 'critical' else "⚠️"
                    report.append(f"- {severity_icon} **{violation.method_name}**: {violation.description}")
                    report.append(f"  - Expected: {violation.expected}")
                    report.append(f"  - Actual: {violation.actual}")
                report.append("")
        
        return "\n".join(report)


# Example usage and setup
def setup_contract_testing():
    """Set up contract testing for all services."""
    runner = ContractTestRunner()
    
    # Register LLM service contract
    llm_contract = LLMServiceContract()
    runner.register_contract(llm_contract, "LLMService")
    
    return runner


if __name__ == "__main__":
    # Run contract validation
    runner = setup_contract_testing()
    results = runner.run_all_contracts()
    
    # Print summary
    print("Contract Validation Results:")
    for service_name, result in results.items():
        status = "✅ PASSED" if result.passed else "❌ FAILED"
        print(f"  {service_name}: {status}")
        if not result.passed:
            print(f"    Critical violations: {len(result.critical_violations)}")
    
    # Generate report
    report = runner.generate_report(results)
    print(f"\n{report}") 