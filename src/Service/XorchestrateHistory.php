<?php

declare(strict_types=1);

namespace App\Service;

use App\Exception\RegistryConflictException;
use App\Exception\RegistryNotFoundException;
use Doctrine\DBAL\Connection;

/** Mercure can arrive early, late or repeatedly. Only a committed HTTP page advances a feed. */
final readonly class XorchestrateHistory
{
    public function __construct(private Connection $connection)
    {
    }

    public function checkpoints(string $id): array
    {
        return $this->positions($id, false);
    }

    /** @param list<array{seq: int, payload: array}> $rows */
    public function ingest(string $id, string $stream, array $rows, ?int $after, ?int $next): array
    {
        self::validateStream($stream);
        if (!array_is_list($rows) || count($rows) > 100 || (null === $after) !== (null === $next)) {
            throw new \InvalidArgumentException('Expected up to 100 observations and either both HTTP cursors or neither.');
        }
        $last = $after;
        foreach ($rows as $row) {
            if (!is_int($row['seq'] ?? null) || $row['seq'] < 1 || !is_array($row['payload'] ?? null) || array_is_list($row['payload'])) {
                throw new \InvalidArgumentException('Each observation needs a positive sequence and an object payload.');
            }
            if (null !== $after && ($row['seq'] <= $last || ('events' === $stream && $row['seq'] !== $last + 1))) {
                throw new \InvalidArgumentException('Invalid HTTP observation order.');
            }
            $last = $row['seq'];
        }
        // Telemetry may filter observations, even an entire page. Its next_after is authoritative.
        if (null !== $after && ($after < 0 || $next < $last || ('events' === $stream && $next !== $last))) {
            throw new \InvalidArgumentException('Invalid HTTP page checkpoint.');
        }

        return $this->connection->transactional(function () use ($id, $stream, $rows, $after, $next): array {
            $positions = $this->positions($id, true);
            if (null !== $after && $after !== $positions[$stream]) {
                throw new RegistryConflictException('History advanced. Resume from the current checkpoints.');
            }
            // A live delivery may repeat a sequence within a batch. HTTP pages have distinct keys.
            foreach (null === $after ? array_chunk($rows, 1) : [$rows] as $batch) {
                $this->store($id, $stream, $batch);
            }
            if (null !== $next && $next > $after) {
                $this->connection->update('xorchestrate_session', [$stream.'_after' => $next], ['id' => $id]);
                $positions[$stream] = $next;
            }

            return $positions;
        });
    }

    public function read(string $id, string $stream, int $after, int $limit): array
    {
        self::validateStream($stream);
        if ($after < 0 || $limit < 1 || $limit > 100) {
            throw new \InvalidArgumentException('Expected a nonnegative cursor and a limit from 1 to 100.');
        }
        $rows = $this->connection->fetchAllAssociative(
            'SELECT seq, payload FROM xorchestrate_observation WHERE orchestration_id = ? AND stream = ? AND seq > ? ORDER BY seq LIMIT ?',
            [$id, $stream, $after, $limit],
        );

        return array_map(static fn (array $row): array => [
            'seq' => (int) $row['seq'],
            'payload' => json_decode($row['payload'], true, 64, JSON_THROW_ON_ERROR),
        ], $rows);
    }

    private function store(string $id, string $stream, array $rows): void
    {
        // A live controller inbox event can include a message omitted from HTTP history.
        // Preserve that enrichment in either order. Any other difference aborts the whole page.
        $count = $this->connection->executeStatement(<<<'SQL'
            INSERT INTO xorchestrate_observation AS saved (orchestration_id, stream, seq, payload)
            SELECT ?, ?, seq, payload FROM jsonb_to_recordset(CAST(? AS jsonb)) AS page(seq bigint, payload jsonb)
            ON CONFLICT (orchestration_id, stream, seq) DO UPDATE SET payload = saved.payload || EXCLUDED.payload
            WHERE saved.payload = EXCLUDED.payload
               OR (saved.stream = 'events' AND saved.payload->>'type' = 'message.created'
                   AND (saved.payload - 'message' = EXCLUDED.payload OR EXCLUDED.payload - 'message' = saved.payload))
            SQL, [$id, $stream, json_encode($rows, JSON_THROW_ON_ERROR)]);
        if (count($rows) !== (int) $count) {
            throw new RegistryConflictException('Conflicting payloads for one observation.');
        }
    }

    private function positions(string $id, bool $lock): array
    {
        $row = $this->connection->fetchAssociative(
            'SELECT events_after, telemetry_after FROM xorchestrate_session WHERE id = ?'.($lock ? ' FOR UPDATE' : ''),
            [$id],
        );
        if (false === $row) {
            throw new RegistryNotFoundException('The orchestration was not found.');
        }

        return ['events' => (int) $row['events_after'], 'telemetry' => (int) $row['telemetry_after']];
    }

    private static function validateStream(string $stream): void
    {
        if (!in_array($stream, ['events', 'telemetry'], true)) {
            throw new \InvalidArgumentException('Unknown history stream.');
        }
    }
}
