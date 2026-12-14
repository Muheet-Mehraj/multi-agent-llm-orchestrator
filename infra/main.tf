terraform {
  required_providers {
    kubernetes = { source = "hashicorp/kubernetes", version = "2.36.0" }
    helm       = { source = "hashicorp/helm", version = "2.17.0" }
  }
}
provider "kubernetes" {
  config_path    = pathexpand("~/.kube/config")
  config_context = "kind-orch"
}
provider "helm" {
  kubernetes {
    config_path    = pathexpand("~/.kube/config")
    config_context = "kind-orch"
  }
}
resource "kubernetes_namespace" "local" {
  for_each = toset(["orch", "argocd", "monitoring", "keda", "sealed"])
  metadata {
    name = each.key
  }
}
locals {
  releases = {
    argocd  = ["argocd", "https://argoproj.github.io/argo-helm", "argo-cd", "7.8.26"]
    keda    = ["keda", "https://kedacore.github.io/charts", "keda", "2.17.0"]
    sealed  = ["sealed", "https://bitnami.github.io/sealed-secrets", "sealed-secrets", "2.17.2"]
    monitor = ["monitoring", "https://prometheus-community.github.io/helm-charts", "kube-prometheus-stack", "70.4.2"]
    loki    = ["monitoring", "https://grafana.github.io/helm-charts", "loki", "6.29.0"]
    alloy   = ["monitoring", "https://grafana.github.io/helm-charts", "alloy", "0.12.5"]
  }
}
resource "helm_release" "local" {
  for_each   = local.releases
  name       = each.key
  namespace  = kubernetes_namespace.local[each.value[0]].metadata[0].name
  repository = each.value[1]
  chart      = each.value[2]
  version    = each.value[3]
  timeout    = 900
  values     = fileexists("${path.module}/${each.key}.yaml") ? [file("${path.module}/${each.key}.yaml")] : []
}
