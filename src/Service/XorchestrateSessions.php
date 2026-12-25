<?php

declare(strict_types=1);

namespace App\Service;

use App\Exception\RegistryConflictException;
use App\Exception\RegistryNotFoundException;
use Doctrine\DBAL\Connection;

/** Local project authority. The host supplies observations, never a replacement for the desired team. */
final readonly class XorchestrateSessions
{
    public function __construct(
        private Connection $db,
        private ProjectRegistry $projects,
        private RegistryWrites $writes,
        private XorchestrateHistory $history,
    ) {
    }

    public function prepare(string $projectId, array $input): array
    {
        $projectId = ProjectRegistry::canonicalId($projectId);
        foreach (['request_id', 'orchestration_id'] as $key) {
            $input[$key] = ProjectRegistry::canonicalId($input[$key] ?? '');
        }
        $desired = $input['desired'] ?? [];
        $actors = $desired['actors'] ?? null;
        if (array_diff(array_keys($input), ['request_id', 'orchestration_id', 'expected_version', 'revision', 'setup_sha256', 'desired'])
            || !is_int($input['expected_version'] ?? null)
            || !preg_match('/\A[a-f0-9]{40}(?:[a-f0-9]{24})?\z/', $input['revision'] ?? '')
            || !preg_match('/\A[a-f0-9]{64}\z/', $input['setup_sha256'] ?? '')
            || !is_array($actors) || !array_is_list($actors) || !in_array($desired['lead'] ?? null, $actors, true)
            || array_filter($actors, 'is_string') !== $actors || count(array_unique($actors)) !== count($actors)
            || !is_array($desired['relationships'] ?? null)
            || array_diff(array_keys($desired), ['actors', 'lead', 'relationships', 'roles'])) {
            throw new \InvalidArgumentException('Invalid session identity, revision, setup digest or organization.');
        }

        return $this->writes->commit('prepare_xorchestrate', $projectId, $input, function () use ($projectId, $input, $desired): array {
            if ($this->projects->get($projectId)['version'] !== $input['expected_version']) {
                throw new RegistryConflictException('Project metadata changed before preparation.');
            }
            $id = $input['orchestration_id'];
            if ($this->db->fetchOne('SELECT 1 FROM xorchestrate_session WHERE id = ? OR (project_id = ? AND removed_at IS NULL)', [$id, $projectId])) {
                throw new RegistryConflictException('The session identity is taken or the project already has an active binding.');
            }
            $this->db->insert('xorchestrate_session', [
                'id' => $id, 'project_id' => $projectId, 'project_version' => $input['expected_version'],
                'revision' => $input['revision'], 'setup_sha256' => $input['setup_sha256'],
                'desired' => json_encode($desired, JSON_THROW_ON_ERROR),
            ]);

            return ['schema_version' => 1, 'project_id' => $projectId, 'orchestration_id' => $id];
        });
    }

    /** This projection is shared with MCP and the project page. Keep all free-form worker content private. */
    public function status(string $projectId): array
    {
        $project = $this->projects->get($projectId);
        $summary = ['schema_version' => 1, 'project_id' => $project['project_id']];
        $row = $this->db->fetchAssociative(
            'SELECT id, project_version, revision, prepared_at, observed_at, observed, CAST(termination IS NOT NULL AS INTEGER) AS confirmed,
                    removed_at, CAST(forced AS INTEGER) AS forced, CAST(interruption IS NOT NULL AS INTEGER) AS interrupted,
                    events_after, telemetry_after
             FROM xorchestrate_session WHERE project_id = ? ORDER BY (removed_at IS NULL) DESC, prepared_at DESC LIMIT 1',
            [$project['project_id']],
        );
        if (!$row) {
            return $summary + ['state' => 'unconfigured', 'binding' => null];
        }
        $worker = json_decode($row['observed'] ?? '{}', true, 16, JSON_THROW_ON_ERROR);
        $state = match (true) {
            null !== $row['removed_at'] => 'removed',
            (bool) $row['confirmed'] => 'terminated',
            (bool) $row['interrupted'] => 'interrupted',
            $project['version'] !== (int) $row['project_version'] => 'stale',
            default => 'prepared',
        };

        return $summary + ['state' => $state, 'binding' => [
            'orchestration_id' => $row['id'], 'project_version' => (int) $row['project_version'],
            'revision' => $row['revision'], 'prepared_at' => $row['prepared_at'],
            'observed_at' => $row['observed_at'], 'runtime' => $worker['state'] ?? 'unknown',
            'previous_exit' => $worker['previous_exit'] ?? null,
            'ready' => $worker['ready'] ?? null, 'accepting_work' => $worker['accepting_work'] ?? null,
            'events_after' => (int) $row['events_after'], 'telemetry_after' => (int) $row['telemetry_after'],
            'confirmed' => (bool) $row['confirmed'], 'forced' => (bool) $row['forced'], 'removed_at' => $row['removed_at'],
        ]];
    }

    /** Trusted host bridge. Identity checks, checkpoint advances and finalization share the same row lock. */
    public function exchange(string $projectId, string $action, array $input): array
    {
        $projectId = ProjectRegistry::canonicalId($projectId);
        $id = ProjectRegistry::canonicalId($input['orchestration_id'] ?? '');

        return $this->db->transactional(function () use ($projectId, $id, $action, $input): array {
            $row = $this->db->fetchAssociative('SELECT * FROM xorchestrate_session WHERE project_id = ? AND id = ? FOR UPDATE', [$projectId, $id]);
            if (!$row) {
                throw new RegistryNotFoundException('Session does not belong to this project.');
            }
            if ('history' === $action) {
                return ['rows' => $this->history->read($id, $input['stream'], $input['after'], $input['limit'])];
            }
            if ('session' === $action) {
                $snapshot = ['setup_sha256' => $row['setup_sha256'], 'removed' => null !== $row['removed_at'],
                    'stale' => $this->projects->get($projectId)['version'] !== (int) $row['project_version'],
                    'positions' => $this->history->checkpoints($id)];
                foreach (['desired', 'organization', 'termination', 'interruption', 'observed'] as $field) {
                    $snapshot[$field] = json_decode($row[$field] ?? 'null', true, 64, JSON_THROW_ON_ERROR);
                }

                return $snapshot;
            }
            if (null !== $row['removed_at']) {
                throw new RegistryConflictException('This session has already been removed.');
            }
            if ('ingest' === $action && null === $row['termination']) {
                return $this->history->ingest($id, $input['stream'], $input['rows'], $input['after'], $input['next']);
            }
            $report = $input['report'] ?? [];
            if ('removed' === $action) {
                $force = true === ($input['force'] ?? false);
                if (!$force && null === $row['termination']) {
                    throw new RegistryConflictException('No confirmed termination receipt.');
                }
                $this->db->executeStatement('UPDATE xorchestrate_session SET removed_at = now(), forced = ? WHERE id = ?', [$force ? 1 : 0, $id]);
            } elseif (null !== $row['termination']) {
                throw new RegistryConflictException('The termination receipt is final.');
            } elseif ('organization' === $action) {
                if (($report['orchestration_id'] ?? null) !== $id) {
                    throw new RegistryConflictException('Organization belongs to another worker.');
                }
                $this->db->update('xorchestrate_session', ['organization' => json_encode($report, JSON_THROW_ON_ERROR)], ['id' => $id]);
            } elseif (($report['orchestration_id'] ?? null) !== $id) {
                throw new RegistryConflictException('Worker identity mismatch.');
            } elseif ('observe' === $action) {
                if (!in_array($report['state'] ?? null, ['running', 'starting', 'ready', 'draining', 'interrupted', 'terminated', 'failed', 'unreachable', 'degraded'], true)) {
                    throw new \InvalidArgumentException('Unknown worker state.');
                }
                $safe = ['state' => $report['state']];
                foreach (['ready', 'accepting_work'] as $flag) {
                    $safe[$flag] = is_bool($report[$flag] ?? null) ? $report[$flag] : null;
                }
                if ('unconfirmed' === ($report['previous_exit'] ?? null)) {
                    $safe['previous_exit'] = 'unconfirmed';
                }
                $this->db->executeStatement('UPDATE xorchestrate_session SET observed = ?, observed_at = now() WHERE id = ?', [json_encode($safe, JSON_THROW_ON_ERROR), $id]);
            } elseif ('interruption' === $action) {
                if ('interrupted' !== ($report['state'] ?? null) || 'unconfirmed' !== ($report['outcome'] ?? null)) {
                    throw new RegistryConflictException('Invalid interruption report.');
                }
                $this->db->update('xorchestrate_session', ['interruption' => json_encode($report, JSON_THROW_ON_ERROR)], ['id' => $id]);
            } elseif ('receipt' === $action) {
                if (null !== $row['interruption']) {
                    throw new RegistryConflictException('An interrupted drain cannot be confirmed.');
                }
                if ('terminated' !== ($report['state'] ?? null) || 'confirmed' !== ($report['outcome'] ?? null)) {
                    throw new RegistryConflictException('Termination is unconfirmed.');
                }
                foreach ($this->history->checkpoints($id) as $stream => $after) {
                    $position = $report['durable_positions'][$stream] ?? null;
                    if (!is_int($position) || $position < 0 || $after < $position) {
                        throw new RegistryConflictException('Final worker history is still pending.');
                    }
                }
                $this->db->update('xorchestrate_session', ['termination' => json_encode($report, JSON_THROW_ON_ERROR)], ['id' => $id]);
            } else {
                throw new \InvalidArgumentException('Unknown session operation.');
            }

            return ['orchestration_id' => $id, 'accepted' => true];
        });
    }
}
