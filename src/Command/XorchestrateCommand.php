<?php

declare(strict_types=1);

namespace App\Command;

use App\Mcp\RegistryResult;
use App\Service\XorchestrateSessions;
use Symfony\Component\Console\Attribute\AsCommand;
use Symfony\Component\Console\Command\Command;
use Symfony\Component\Console\Input\InputArgument;
use Symfony\Component\Console\Input\InputInterface;
use Symfony\Component\Console\Output\OutputInterface;

#[AsCommand(name: 'xorgate:xorchestrate', description: 'Project session status and local host adapter bridge (JSON on stdin).')]
final class XorchestrateCommand extends Command
{
    public function __construct(private readonly XorchestrateSessions $sessions)
    {
        parent::__construct();
    }

    protected function configure(): void
    {
        $this->addArgument('action', InputArgument::REQUIRED)->addArgument('project', InputArgument::REQUIRED);
    }

    protected function execute(InputInterface $input, OutputInterface $output): int
    {
        try {
            $project = $input->getArgument('project');
            $action = $input->getArgument('action');
            $data = 'status' === $action ? '{}' : stream_get_contents(STDIN, 4194305);
            if (false === $data || strlen($data) > 4194304) {
                throw new \InvalidArgumentException('Session input exceeds 4 MiB.');
            }
            $body = json_decode($data, true, 64, JSON_THROW_ON_ERROR);
            $result = match ($action) {
                'status' => $this->sessions->status($project),
                'prepare' => $this->sessions->prepare($project, $body),
                default => $this->sessions->exchange($project, $action, $body),
            };
            $code = Command::SUCCESS;
        } catch (\Throwable $error) {
            $result = RegistryResult::error($error);
            $code = Command::FAILURE;
        }
        $output->writeln(json_encode($result, JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES), OutputInterface::OUTPUT_RAW);

        return $code;
    }
}
