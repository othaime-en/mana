environment         = "dev"
az_count            = 2
single_nat_gateway  = true
node_instance_types = ["t3.large"]
node_count          = { min = 2, desired = 2, max = 3 }
