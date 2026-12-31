environment         = "production"
az_count            = 3
single_nat_gateway  = false
node_instance_types = ["m6i.large"]
node_count          = { min = 3, desired = 3, max = 6 }
