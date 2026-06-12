"""Vendor-neutral, clean-room reference implementation of a Workday MCP server.

This package reproduces the architecture of a production Workday Model Context
Protocol server without any company-specific data. It is meant as a learning
reference for teams building their own Workday MCP integrations.

Public surface:
    - workday_mcp_reference.server.main: console entrypoint
    - workday_mcp_reference.config: flat configuration module
    - workday_mcp_reference.workday.client.WorkdayClient: REST + SOAP client
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
