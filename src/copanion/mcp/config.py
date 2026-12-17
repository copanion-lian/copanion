"""
MCP configuration loading and validation.

Supports Claude Desktop / Cursor compatible config format.
Config can be loaded from a JSON file (mcp_config.json) or passed as a dict.
"""

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger


@dataclass
class MCPServerConfig:
    """Configuration for a single MCP server.
    
    Attributes:
        name: Unique identifier for this server.
        command: Executable to run (stdio transport).
        args: Command line arguments (stdio transport).
        env: Additional environment variables.
        cwd: Working directory for subprocess (stdio transport).
        url: Server URL endpoint (SSE/HTTP transport).
        headers: HTTP headers for remote connection.
    """
    name: str
    command: Optional[str] = None
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    cwd: Optional[str] = None
    url: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict)

    @property
    def transport_type(self) -> str:
        """Determine transport type based on config fields.
        
        Returns:
            'stdio' if command is set, 'sse' if url is set.
        """
        if self.url:
            return "sse"
        return "stdio"

    def validate(self) -> None:
        """Validate the server configuration.
        
        Raises:
            ValueError: If configuration is invalid.
        """
        if not self.command and not self.url:
            raise ValueError(
                f"MCP server '{self.name}': must specify either 'command' (stdio) "
                f"or 'url' (SSE/HTTP)"
            )
        if self.command and self.url:
            raise ValueError(
                f"MCP server '{self.name}': cannot specify both 'command' and 'url'"
            )


@dataclass
class MCPConfig:
    """Configuration for all MCP servers.
    
    Compatible with Claude Desktop / Cursor config format:
    
    {
        "mcpServers": {
            "server-name": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
                "env": {"KEY": "value"}
            },
            "remote-server": {
                "url": "http://localhost:3001/mcp",
                "headers": {"Authorization": "Bearer token"}
            }
        }
    }
    """
    servers: Dict[str, MCPServerConfig] = field(default_factory=dict)

    @staticmethod
    def _expand_env_vars(value: str) -> str:
        """Expand ${VAR} references in a string using os.environ.
        
        Supports ${VAR} syntax. Unresolved variables are left as-is.
        """
        def _replace(match: re.Match) -> str:
            var_name = match.group(1)
            return os.environ.get(var_name, match.group(0))
        return re.sub(r'\$\{([^}]+)\}', _replace, value)

    @classmethod
    def _expand_env_in_data(cls, data: Any) -> Any:
        """Recursively expand ${VAR} in all string values of a config structure."""
        if isinstance(data, str):
            return cls._expand_env_vars(data)
        if isinstance(data, dict):
            return {k: cls._expand_env_in_data(v) for k, v in data.items()}
        if isinstance(data, list):
            return [cls._expand_env_in_data(item) for item in data]
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MCPConfig":
        """Create config from a dictionary.
        
        Supports both "mcpServers" (Claude Desktop format) and "mcp_servers" keys.
        String values support ${ENV_VAR} expansion from os.environ (including .env).
        
        Args:
            data: Configuration dictionary.
            
        Returns:
            MCPConfig instance.
        """
        # Expand ${VAR} references in all string values
        data = cls._expand_env_in_data(data)

        # Support both key formats
        servers_data = data.get("mcpServers", data.get("mcp_servers", {}))
        
        servers = {}
        for name, server_data in servers_data.items():
            config = MCPServerConfig(
                name=name,
                command=server_data.get("command"),
                args=server_data.get("args", []),
                env=server_data.get("env", {}),
                cwd=server_data.get("cwd"),
                url=server_data.get("url"),
                headers=server_data.get("headers", {}),
            )
            config.validate()
            servers[name] = config
        
        return cls(servers=servers)

    @classmethod
    def from_file(cls, path: str) -> "MCPConfig":
        """Load config from a JSON file.
        
        Args:
            path: Path to the JSON config file.
            
        Returns:
            MCPConfig instance.
            
        Raises:
            FileNotFoundError: If config file doesn't exist.
            json.JSONDecodeError: If config file is invalid JSON.
        """
        config_path = Path(path)
        if not config_path.exists():
            raise FileNotFoundError(f"MCP config file not found: {path}")
        
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        
        logger.info(f"Loaded MCP config from {path}")
        return cls.from_dict(data)

    @classmethod
    def discover(cls, search_paths: Optional[List[str]] = None) -> Optional["MCPConfig"]:
        """Auto-discover MCP config file from standard locations.
        
        Search order:
        1. MCP_CONFIG_PATH environment variable
        2. Provided search paths
        3. ./mcp_config.json (current directory)
        4. ./mcp.json
        
        Args:
            search_paths: Additional paths to search.
            
        Returns:
            MCPConfig if found, None otherwise.
        """
        candidates = []
        
        # 1. Environment variable
        env_path = os.environ.get("MCP_CONFIG_PATH")
        if env_path:
            candidates.append(env_path)
        
        # 2. Provided search paths
        if search_paths:
            candidates.extend(search_paths)
        
        # 3. Standard locations
        candidates.extend([
            "mcp_config.json",
            "mcp.json",
        ])
        
        for candidate in candidates:
            path = Path(candidate)
            if path.exists():
                try:
                    config = cls.from_file(str(path))
                    logger.info(
                        f"Auto-discovered MCP config at {path} "
                        f"with {len(config.servers)} server(s)"
                    )
                    return config
                except (json.JSONDecodeError, ValueError) as e:
                    logger.warning(f"Invalid MCP config at {path}: {e}")
                    continue
        
        return None

    def is_empty(self) -> bool:
        """Check if config has no servers."""
        return len(self.servers) == 0
