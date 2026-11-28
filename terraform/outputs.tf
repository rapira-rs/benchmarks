output "server_public_ip" {
  value = google_compute_instance.server.network_interface[0].access_config[0].nat_ip
}

output "server_private_ip" {
  value = google_compute_instance.server.network_interface[0].network_ip
}

output "loader_public_ips" {
  value = google_compute_instance.loader[*].network_interface[0].access_config[0].nat_ip
}

output "loader_private_ips" {
  value = google_compute_instance.loader[*].network_interface[0].network_ip
}

# The image the VMs actually boot, not the data source's newest family image.
output "image" {
  value = google_compute_instance.server.boot_disk[0].initialize_params[0].image
}

output "server_machine_type" {
  value = var.server_machine_type
}

output "loader_machine_type" {
  value = var.loader_machine_type
}

output "loader_count" {
  value = var.loader_count
}

output "key_file" {
  value = local_sensitive_file.key.filename
}

output "placement_policy" {
  value = google_compute_resource_policy.rig.name
}

output "rig_name" {
  value = var.rig_name
}

output "zone" {
  value = var.zone
}

output "ttl_minutes" {
  value = var.ttl_minutes
}
