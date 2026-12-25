<?php

declare(strict_types=1);

namespace App\Mcp;

use App\Service\XorchestrateSessions;
use Mcp\Capability\Attribute\McpTool;
use Mcp\Capability\Attribute\Schema;

final readonly class XorchestrateTools
{
    public function __construct(private XorchestrateSessions $sessions)
    {
    }

    #[McpTool(name: 'xorgate_xorchestrate_status', description: 'Read the last recorded project session, readiness and recovery positions. No worker request or Docker action.', outputSchema: [
        'type' => 'object',
        'oneOf' => [
            ['required' => ['schema_version', 'project_id', 'state', 'binding']],
            ['required' => ['schema_version', 'accepted', 'error']],
        ],
    ])]
    #[Schema(additionalProperties: false)]
    public function status(#[Schema(maxLength: 36)] string $projectId): array
    {
        try {
            return $this->sessions->status($projectId);
        } catch (\Throwable $exception) {
            return RegistryResult::error($exception);
        }
    }
}
