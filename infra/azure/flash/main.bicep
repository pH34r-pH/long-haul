targetScope = 'resourceGroup'

@description('Region for the Flash gateway.')
param location string = 'westus2'

@description('Suffix shared with the existing fleet resources.')
param nameSuffix string

@description('Existing Key Vault holding the gateway keys.')
param keyVaultName string

@description('Browser origin allowed to call the gateway.')
param allowedOrigin string = 'https://flash.tyharbin.com'

@description('Entra app registration the download page signs in to (single tenant, this tenant).')
param downloadClientId string

@description('Entra object id of the one account allowed to download the build.')
param ownerObjectId string

var functionName = 'longhaul-flash-${nameSuffix}'
var storageName = 'lhflash${replace(nameSuffix, '-', '')}'
var storageBlobDataContributor = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
var keyVaultSecretsUser = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
var tags = {
  project: 'long-haul'
  purpose: 'flash-gateway'
  environment: 'reference'
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageName
  location: location
  tags: tags
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource containers 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = [for name in ['app-package', 'flash-state', 'releases']: {
  parent: blobService
  name: name
  properties: { publicAccess: 'None' }
}]

resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: '${functionName}-plan'
  location: location
  tags: tags
  kind: 'functionapp'
  sku: { name: 'FC1', tier: 'FlexConsumption' }
  properties: { reserved: true }
}

resource keyVault 'Microsoft.KeyVault/vaults@2023-07-01' existing = {
  name: keyVaultName
}

resource functionApp 'Microsoft.Web/sites@2024-04-01' = {
  name: functionName
  location: location
  tags: tags
  kind: 'functionapp,linux'
  identity: { type: 'SystemAssigned' }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    publicNetworkAccess: 'Enabled'
    siteConfig: {
      minTlsVersion: '1.2'
      ftpsState: 'Disabled'
      cors: { allowedOrigins: [allowedOrigin] }
      appSettings: [
        { name: 'AzureWebJobsStorage__accountName', value: storage.name }
        { name: 'AzureWebJobsStorage__credential', value: 'managedidentity' }
        { name: 'FLASH_STORAGE_URL', value: storage.properties.primaryEndpoints.blob }
        { name: 'FLASH_CLAIM_KEY', value: '@Microsoft.KeyVault(SecretUri=${keyVault.properties.vaultUri}secrets/flash-claim-key/)' }
        { name: 'FLASH_TENANT_ID', value: tenant().tenantId }
        { name: 'FLASH_CLIENT_ID', value: downloadClientId }
        { name: 'FLASH_OWNER_OBJECT_ID', value: ownerObjectId }
      ]
    }
    functionAppConfig: {
      deployment: {
        storage: {
          type: 'blobContainer'
          value: '${storage.properties.primaryEndpoints.blob}app-package'
          authentication: { type: 'SystemAssignedIdentity' }
        }
      }
      // A public endpoint: keep the blast radius of abuse small.
      scaleAndConcurrency: { maximumInstanceCount: 4, instanceMemoryMB: 2048 }
      runtime: { name: 'python', version: '3.11' }
    }
  }
  dependsOn: [containers]
}

resource storageRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, functionApp.id, storageBlobDataContributor)
  scope: storage
  properties: {
    roleDefinitionId: storageBlobDataContributor
    principalId: functionApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource secretsRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(keyVault.id, functionApp.id, keyVaultSecretsUser)
  scope: keyVault
  properties: {
    roleDefinitionId: keyVaultSecretsUser
    principalId: functionApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

output functionName string = functionApp.name
output functionHostname string = functionApp.properties.defaultHostName
output storageName string = storage.name
output storageBlobEndpoint string = storage.properties.primaryEndpoints.blob
