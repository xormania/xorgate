<?php

declare(strict_types=1);

namespace App\Service;

use App\Exception\RegistryConflictException;
use Doctrine\DBAL\Connection;
use Doctrine\DBAL\Exception as DatabaseException;

/**
 * Serialize admission and replay across all project mutations.
 * Callers supply normalized inputs. Only public receipts belong in the journal.
 */
final readonly class RegistryWrites
{
    public function __construct(private Connection $connection, private RegistryLimits $limits)
    {
    }

    public function commit(string $action, ?string $projectId, array $payload, callable $operation): array
    {
        // Hash the request before resolving defaults: metadata edits must not change retry semantics.
        $hashPayload = $payload;
        unset($hashPayload['request_id']);
        $digest = hash('sha256', self::json(['action' => $action, 'project_id' => $projectId, 'input' => $hashPayload]));

        try {
            return $this->connection->transactional(function () use ($action, $projectId, $payload, $digest, $operation): array {
                $this->limits->lock();
                $request = $this->connection->fetchAssociative('SELECT payload_sha256, response FROM registry_request WHERE id = ?', [$payload['request_id']]);
                if (false !== $request) {
                    if (!hash_equals($request['payload_sha256'], $digest)) {
                        throw new RegistryConflictException('The request ID was already used with different inputs or scope.');
                    }

                    return json_decode($request['response'], true, 32, JSON_THROW_ON_ERROR);
                }
                $this->limits->assertCapacity($action);
                $result = $operation();
                $this->connection->insert('registry_request', [
                    'id' => $payload['request_id'], 'action' => $action,
                    'project_id' => $result['project_id'],
                    'resource_id' => $result['orchestration_id'] ?? $result['execution_id'] ?? $result['project_id'],
                    'payload_sha256' => $digest, 'response' => self::json($result),
                    'created_at' => (new \DateTimeImmutable('now', new \DateTimeZone('UTC')))->format('Y-m-d\TH:i:s.uP'),
                ]);

                return $result;
            });
        } catch (DatabaseException|\JsonException) {
            throw new \RuntimeException('Project registry is unavailable. Verify database readiness.');
        }
    }

    private static function json(array $value): string
    {
        return json_encode($value, JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
    }
}
