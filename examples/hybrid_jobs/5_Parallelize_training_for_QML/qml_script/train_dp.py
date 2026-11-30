import json
import os

import numpy as np

# PyTorch native distributed data parallel
import torch
import torch.distributed as dist
import torch.nn.functional as F

# Dataset
from qml_script.helper_funs import get_device, sonar_dataset

# Network definition
from qml_script.model import DressedQNN
from torch import optim
from torch.nn.parallel import DistributedDataParallel as DDP
from torch.optim.lr_scheduler import StepLR

from braket.jobs import save_job_result
from braket.jobs.metrics import log_metric


def main():
    input_dir = os.environ["AMZN_BRAKET_INPUT_DIR"]
    output_dir = os.environ["AMZN_BRAKET_JOB_RESULTS_DIR"]
    hp_file = os.environ["AMZN_BRAKET_HP_FILE"]
    qc_dev_string = os.environ["AMZN_BRAKET_DEVICE_ARN"]

    # Hyperparameters ##########
    with open(hp_file, "r") as f:
        hyperparams = json.load(f)
    print("hyperparams: ", hyperparams)

    nwires = int(hyperparams["nwires"])
    ndata = int(hyperparams["ndata"])
    batch_size = int(hyperparams["batch_size"])
    epochs = int(hyperparams["epochs"])
    gamma = float(hyperparams["gamma"])
    lr = float(hyperparams["lr"])
    seed = int(hyperparams["seed"])

    torch.manual_seed(seed)
    np.random.seed(seed)

    # DP setup ##########
    backend = "nccl" if torch.cuda.is_available() else "gloo"
    dist.init_process_group(backend=backend, init_method="env://")
    dp_info = {
        "world_size": dist.get_world_size(),
        "rank": dist.get_rank(),
        "local_rank": int(os.environ.get("LOCAL_RANK", "0")),
    }
    batch_size //= dp_info["world_size"]
    batch_size = max(batch_size, 1)
    print("dp_info: ", dp_info)

    # Dataset ##########
    train_dataset = sonar_dataset(ndata, input_dir)

    # Create sampler for distributed training
    train_sampler = torch.utils.data.distributed.DistributedSampler(
        train_dataset,
        num_replicas=dp_info["world_size"],
        rank=dp_info["rank"],
    )
    train_loader = torch.utils.data.DataLoader(
        train_dataset,
        batch_size=batch_size,
        shuffle=False,
        num_workers=0,
        pin_memory=torch.cuda.is_available(),
        sampler=train_sampler,
    )

    # quantum model ##########
    qc_dev = get_device(nwires, qc_dev_string)
    qc_dev_name = qc_dev.name

    if qc_dev_name == "lightning.gpu":
        torch.cuda.set_device(dp_info["local_rank"])
        device = torch.device(f"cuda:{dp_info['local_rank']}")
        model = DDP(DressedQNN(qc_dev).to(device), device_ids=[dp_info["local_rank"]])
    else:
        device = torch.device("cpu")
        model = DDP(DressedQNN(qc_dev).to(device))

    optimizer = optim.Adam(model.parameters(), lr=lr)
    scheduler = StepLR(optimizer, step_size=1, gamma=gamma)

    # Optimization ##########
    for epoch in range(1, epochs + 1):
        train_sampler.set_epoch(epoch)
        loss_before = train(dp_info, model, device, train_loader, optimizer, epoch)
        scheduler.step()

        # Log the loss before the update step as a metric
        if dp_info["rank"] == 0:
            log_metric(
                metric_name="Loss",
                value=loss_before,
                iteration_number=epoch,
            )

        # Sync all ranks at the end of each epoch so rank-0-only work
        # (logging, saving) doesn't desync the next iteration's all-reduce.
        dist.barrier()

    if dp_info["rank"] == 0:
        print("Training Finished!!")
        torch.save(model.state_dict(), f"{output_dir}/test_local.pt")
        save_job_result({"last loss": float(loss_before.detach().cpu())})

    dist.destroy_process_group()


def train(dp_info, model, device, train_loader, optimizer, epoch):
    model.train()
    for batch_idx, (data, target) in enumerate(train_loader):
        data, target = data.to(device), target.to(device)

        optimizer.zero_grad()
        output = model(data)

        loss = F.margin_ranking_loss(output, torch.zeros_like(output), target, margin=0.1)

        loss.backward()
        optimizer.step()
        if dp_info["rank"] == 0:
            print(
                "Train Epoch: {} [{}/{} ({:.0f}%)]\tLoss: {:.6f}".format(
                    epoch,
                    batch_idx * len(data) * dp_info["world_size"],
                    len(train_loader.dataset),
                    100.0 * batch_idx / len(train_loader),
                    loss.item(),
                ),
            )

    return loss


if __name__ == "__main__":
    main()
