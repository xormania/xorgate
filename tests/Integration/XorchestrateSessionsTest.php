<?php

declare(strict_types=1);

namespace App\Tests\Integration;

use App\Exception\RegistryConflictException;
use App\Exception\RegistryNotFoundException;
use App\Service\ProjectRegistry;
use App\Service\XorchestrateHistory;
use App\Service\XorchestrateSessions;
use Doctrine\DBAL\Connection;
use Symfony\Bundle\FrameworkBundle\Test\KernelTestCase;
use Symfony\Component\Uid\Uuid;

final class XorchestrateSessionsTest extends KernelTestCase
{
    private Connection $db;
    private XorchestrateHistory $history;
    private XorchestrateSessions $sessions;
    private ProjectRegistry $projects;
    private string $project;
    private string $id;
    private array $setup;
    private array $receipt;

    protected function setUp(): void
    {
        parent::setUp();
        self::bootKernel();
        $container = self::getContainer();
        $this->db = $container->get(Connection::class);
        self::assertMatchesRegularExpression('~_test[^/]*$~', $this->db->getDatabase());
        $this->db->beginTransaction();
        $this->projects = $container->get(ProjectRegistry::class);
        $this->sessions = $container->get(XorchestrateSessions::class);
        $this->history = new XorchestrateHistory($this->db);
        $this->project = $this->projects->register(['request_id' => self::uuid(), 'name' => 'Workspace'])['project_id'];
        $this->id = self::uuid();
        $this->setup = [
            'request_id' => self::uuid(), 'expected_version' => 1, 'orchestration_id' => $this->id,
            'revision' => str_repeat('a', 40), 'setup_sha256' => str_repeat('b', 64),
            'desired' => ['actors' => ['primary'], 'lead' => 'primary', 'relationships' => []],
        ];
        $this->receipt = $this->sessions->prepare($this->project, $this->setup);
    }

    private static function uuid(): string
    {
        return Uuid::v7()->toRfc4122();
    }

    private function exchange(string $action, array $input = []): array
    {
        return $this->sessions->exchange($this->project, $action, ['orchestration_id' => $this->id] + $input);
    }

    protected function tearDown(): void
    {
        if (isset($this->db) && $this->db->isTransactionActive()) {
            $this->db->rollBack();
        }
        parent::tearDown();
    }

    public function testProjectEditMakesTheBindingStaleWithoutChangingItsReceipt(): void
    {
        $this->projects->update($this->project, [
            'name' => 'New workspace', 'expected_version' => 1, 'request_id' => self::uuid(),
        ]);
        self::assertSame('stale', $this->sessions->status($this->project)['state']);
        self::assertSame($this->receipt, $this->sessions->prepare($this->project, $this->setup));

        $this->expectException(RegistryConflictException::class);
        $this->sessions->prepare($this->project, [
            'request_id' => self::uuid(), 'orchestration_id' => self::uuid(), 'expected_version' => 2,
        ] + $this->setup);
    }

    public function testActualOrganizationDoesNotOverrideDesiredTeamOrLeakIntoPublicStatus(): void
    {
        $actual = ['orchestration_id' => $this->id, 'actors' => ['primary', 'private-reviewer']];
        $this->exchange('organization', ['report' => $actual]);
        $this->exchange('observe', ['report' => [
            'orchestration_id' => $this->id, 'state' => 'running', 'ready' => true, 'accepting_work' => false,
            'detail' => 'private-diagnostic',
        ]]);
        $snapshot = $this->exchange('session');
        self::assertSame(['primary'], $snapshot['desired']['actors']);
        self::assertSame($actual['actors'], $snapshot['organization']['actors']);
        $binding = $this->sessions->status($this->project)['binding'];
        self::assertTrue($binding['ready']);
        self::assertFalse($binding['accepting_work']);
        self::assertStringNotContainsString('private-', json_encode($binding, JSON_THROW_ON_ERROR));

        $other = $this->projects->register(['name' => 'Other project', 'request_id' => self::uuid()]);
        $this->expectException(RegistryNotFoundException::class);
        $this->sessions->exchange($other['project_id'], 'session', ['orchestration_id' => $this->id]);
    }

    public function testRemovalWaitsForBothDurableFeedsAndPreservesHistoryAcrossSessions(): void
    {
        $event = ['seq' => 1, 'payload' => ['type' => 'work.created']];
        $this->exchange('ingest', ['stream' => 'events', 'rows' => [$event], 'after' => 0, 'next' => 1]);
        $report = [
            'orchestration_id' => $this->id, 'state' => 'terminated', 'outcome' => 'confirmed',
            'durable_positions' => ['events' => 1, 'telemetry' => 3], 'telemetry_complete' => true,
            'publication_pending' => true, 'outstanding_work' => [], 'interrupted_operations' => [],
            'unresolved_operations' => [], 'evidence' => [],
        ];
        try {
            $this->exchange('receipt', ['report' => $report]);
            self::fail('A missing telemetry page was accepted as durable.');
        } catch (RegistryConflictException) {
            self::assertNull($this->exchange('session')['termination']);
        }

        $this->exchange('ingest', ['stream' => 'telemetry', 'rows' => [], 'after' => 0, 'next' => 3]);
        $this->exchange('receipt', ['report' => $report]);
        self::assertSame('terminated', $this->sessions->status($this->project)['state']);
        $this->exchange('removed');
        $new = ['request_id' => self::uuid(), 'orchestration_id' => self::uuid()] + $this->setup;
        $this->sessions->prepare($this->project, $new);
        $current = $this->sessions->status($this->project)['binding'];
        self::assertSame($new['orchestration_id'], $current['orchestration_id']);
        self::assertSame(0, $current['events_after']);
        self::assertTrue($this->exchange('session')['termination']['publication_pending']);
        self::assertSame([$event], $this->exchange('history', ['stream' => 'events', 'after' => 0, 'limit' => 10])['rows']);

        $this->expectException(RegistryConflictException::class);
        $this->exchange('ingest', ['stream' => 'telemetry', 'rows' => [], 'after' => 3, 'next' => 4]);
    }

    public function testForcedRemovalNeverInventsConfirmation(): void
    {
        try {
            $this->exchange('removed');
            self::fail('A missing termination receipt did not prevent ordinary removal.');
        } catch (RegistryConflictException) {
            self::assertFalse($this->exchange('session')['removed']);
        }
        $report = ['orchestration_id' => $this->id, 'state' => 'interrupted', 'outcome' => 'unconfirmed'];
        $this->exchange('observe', ['report' => $report]);
        $this->exchange('interruption', ['report' => $report]);
        self::assertSame('interrupted', $this->sessions->status($this->project)['state']);
        $this->exchange('removed', ['force' => true]);
        self::assertSame('unconfirmed', $this->exchange('session')['interruption']['outcome']);
        $status = $this->sessions->status($this->project);
        self::assertSame('removed', $status['state']);
        self::assertTrue($status['binding']['forced']);
        self::assertFalse($status['binding']['confirmed']);
    }

    public function testLiveDuplicatesAndHttpCatchUpPreserveMessagesAndIndependentPositions(): void
    {
        $first = ['seq' => 1, 'payload' => ['type' => 'actor.created']];
        $second = ['seq' => 2, 'payload' => ['type' => 'message.created', 'record_id' => 'reply']];
        $live = $second;
        $live['payload']['message'] = ['body' => 'Ready'];
        self::assertSame(['events' => 0, 'telemetry' => 0], $this->history->ingest($this->id, 'events', [$live, $live], null, null));
        $this->history->ingest($this->id, 'events', [$first, $second], 0, 2);
        $observation = ['seq' => 2, 'payload' => ['observation_id' => 'native:42']];
        $this->history->ingest($this->id, 'telemetry', [$observation], 0, 4);
        $this->history->ingest($this->id, 'telemetry', [], 4, 8);
        $this->history->ingest($this->id, 'telemetry', [$observation], null, null);

        self::assertSame(['events' => 2, 'telemetry' => 8], $this->history->checkpoints($this->id));
        $events = $this->history->read($this->id, 'events', 0, 10);
        self::assertSame([1, 2], array_column($events, 'seq'));
        self::assertSame('Ready', $events[1]['payload']['message']['body']);
        self::assertSame([$observation], $this->history->read($this->id, 'telemetry', 0, 10));

        $this->expectException(RegistryConflictException::class);
        $this->history->ingest($this->id, 'telemetry', [], 4, 9);
    }

    public function testConflictingObservationRollsBackTheWholePage(): void
    {
        $live = ['seq' => 2, 'payload' => ['type' => 'work.created', 'record_id' => 'original']];
        $this->history->ingest($this->id, 'events', [$live], null, null);
        try {
            $this->history->ingest($this->id, 'events', [
                ['seq' => 1, 'payload' => ['type' => 'actor.created']],
                ['seq' => 2, 'payload' => ['type' => 'work.created', 'record_id' => 'different']],
            ], 0, 2);
            self::fail('An already observed event was silently replaced.');
        } catch (RegistryConflictException) {
            self::assertSame(0, $this->history->checkpoints($this->id)['events']);
            $remaining = $this->history->read($this->id, 'events', 0, 10);
            self::assertSame([2], array_column($remaining, 'seq'));
            self::assertSame('original', $remaining[0]['payload']['record_id']);
        }
    }
}
