#!/usr/bin/env python3

from pathlib import Path
import argparse
import configparser
import subprocess
import tarfile

import httpx  # pip install httpx

BASE_DIR = Path(__file__).parent


def get_config(path):
    path = Path(path)

    config = configparser.ConfigParser()
    config.read(path)
    print(f'Используем конфиг: {path.absolute()}')
    return config['API']


def domain_idna(domain):
    return domain.encode('idna').decode('ascii')


def download_certs(client, certs, archive_path, archive_type):
    _certs = {}
    _archive_path = Path(archive_path)
    for domain, cert_id in certs.items():
        archive = _archive_path.joinpath(f'{domain}.{archive_type}')
        with archive.open('wb') as archive_file:
            url = f'{cert_id}/download/'
            params = {'name': domain_idna(domain), 'type': archive_type}
            with client.stream('GET', url, params=params) as response:
                response.raise_for_status()
                for data in response.iter_bytes():
                    archive_file.write(data)

        _certs[domain] = archive
        print(f'Домен {domain}: сертификат скачан в {archive}')

    return _certs


def get_token(api_key):
    with httpx.Client() as client:
        response = client.post('https://panel.netangels.ru/api/gateway/token/',
                               data={'api_key': api_key})
        response.raise_for_status()
    return response.json()['token']


def get_certs(client, domains):
    certs = {}
    for domain in domains:
        idna_name = domain_idna(domain)
        response = client.get('find/',
                              params={
                                  'domains': idna_name,
                                  'is_issued_only': True
                              })
        response.raise_for_status()
        data = response.json()
        for entity in data['entities']:
            entity_domains = entity['domains']
            if domain in entity_domains or idna_name in entity_domains:
                cert_id = entity['id']
                certs[domain] = cert_id
                print(f'Домен {domain}: ID сертификата {cert_id}')
                break
        else:
            raise RuntimeError(f'Домен {domain}: сертификат не найден')
    return certs


def reload_nginx():
    subprocess.run(['nginx', '-t'], check=True)
    subprocess.run(['systemctl', 'reload', 'nginx'], check=True)
    print('Обновлена конфигурация Nginx')


def renew_certs(certs, nginx_ssl):
    for domain, archive in certs.items():
        path = Path(nginx_ssl).joinpath(domain)
        path.mkdir(parents=True, exist_ok=True)

        with tarfile.open(archive) as tar:
            tar.extractall(path=path, filter='data')
        archive.unlink()
        print(f'Домен {domain}: сертификаты распакованы в {path}')


def main(config_path):
    config = get_config(config_path)

    token = get_token(config['api_key'])
    print('Получили токен')

    domains = [d.strip() for d in config['domains'].split(',') if d.strip()]

    with httpx.Client(
            headers={'Authorization': f'Bearer {token}'},
            base_url='https://api-ms.netangels.ru/api/v1/certificates/'
    ) as client:
        certs = get_certs(client, domains)
        certs = download_certs(client, certs, config['archive_path'],
                               config['archive_type'])
    renew_certs(certs, config['nginx_ssl'])
    reload_nginx()


if __name__ == '__main__':

    parser = argparse.ArgumentParser()

    default = BASE_DIR.joinpath('config.ini')
    parser.add_argument('-c',
                        '--config',
                        default=default,
                        help=f'Config path. Default: "{default.absolute()}"')

    args = parser.parse_args()
    main(args.config)
